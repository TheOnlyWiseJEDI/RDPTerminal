"""Advisory availability. No RDP owner or viewer operations run here."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
from ipaddress import ip_address
from itertools import islice
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from threading import Condition, Lock, Thread
from time import monotonic, time

from .availability_io import IO_ERRORS
from .settings import api_credentials
from .storage import mac_address

LOG = logging.getLogger("rdpterminal")
IO_SCRIPT = Path(__file__).with_name("availability_io.py")
FETCH_TIMEOUT = 5
DNS_TIMEOUT = 2
CONCURRENCY = 4
STALE_GRACE = 5


class AvailabilityError(ValueError):
    pass


def io_call(action, address, *, timeout, token=None):
    try:
        result = subprocess.run(
            [sys.executable, "-I", str(IO_SCRIPT), action, address],
            input=token.encode() if token is not None else b"",
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        message = "DNS lookup timed out." if action == "resolve" else "The NetAlertX request timed out."
        raise AvailabilityError(message) from None
    except OSError:
        raise AvailabilityError("Could not start the availability helper.") from None
    if result.returncode:
        raise AvailabilityError(IO_ERRORS.get(result.returncode, "The availability helper failed."))
    return result.stdout


def resolve(host):
    try:
        return [str(ip_address(host))]
    except ValueError:
        # getaddrinfo() accepts shorthand and hexadecimal IPv4 spellings on some hosts.
        if re.fullmatch(r"(?:0[xX][0-9a-fA-F]+|[0-9]+)(?:\.(?:0[xX][0-9a-fA-F]+|[0-9]+))*\.?", host):
            raise AvailabilityError("Enter a complete IP address or a hostname.") from None
        addresses = json.loads(io_call("resolve", host, timeout=DNS_TIMEOUT))
        if not addresses:
            raise AvailabilityError("The address is unsupported.")
        return addresses


@dataclass(frozen=True)
class Result:
    state: str
    reason: str
    error: bool = False


def ping(host):
    try:
        address = resolve(host)[0]
    except AvailabilityError as error:
        return Result("unknown", str(error), True)
    try:
        result = subprocess.run(
            ["ping", "-n", "-c", "1", "-W", "1", "--", address],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=2, check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except FileNotFoundError:
        return Result("unknown", "The ping executable is unavailable.", True)
    except PermissionError:
        return Result("unknown", "The server cannot execute ping.", True)
    except subprocess.TimeoutExpired:
        return Result("unknown", "The ping process timed out.", True)
    except OSError:
        return Result("unknown", "The server could not run ping.", True)
    if result.returncode == 0:
        return Result("online", "ICMP reply received.")
    if result.returncode == 1 and not result.stderr and re.search(
        rb"\b1 packets? transmitted, 0 (?:packets? )?received\b", result.stdout,
    ):
        return Result("offline", "No ICMP reply.")
    return Result("unknown", "Ping could not probe this address. Check ICMP permissions and address support.", True)


@dataclass(frozen=True)
class Device:
    mac: str
    result: Result


def inventory_result(row):
    presence = row.get("devPresentLastScan")
    if type(presence) in (bool, int) and presence in (0, 1):
        return Result("online" if presence else "offline", "NetAlertX last scan.")
    status = (row.get("devStatus") or "").strip().lower()
    if status in {"online", "on-line"}:
        return Result("online", "NetAlertX reports online.")
    if status in {"offline", "off-line", "down"}:
        return Result("offline", "NetAlertX reports offline.")
    return Result("unknown", "NetAlertX did not report a conclusive presence state.")


def inventory_ip(value):
    try:
        address = ip_address(value)
        if not address.is_unspecified:
            return str(address).partition("%")[0]
    except (TypeError, ValueError):
        pass
    return None


class Inventory:
    def __init__(self, body):
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            raise AvailabilityError("NetAlertX returned invalid inventory JSON.") from None
        if not isinstance(data, dict) or data.get("success") is not True or not isinstance(data.get("devices"), list):
            raise AvailabilityError("NetAlertX returned an unsupported inventory response.")
        rows = data["devices"]
        if "count" in data and (type(data["count"]) is not int or data["count"] != len(rows)):
            raise AvailabilityError("NetAlertX returned an incomplete inventory.")
        self.devices = []
        self.by_mac = defaultdict(set)
        self.by_ip = defaultdict(set)
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise AvailabilityError("NetAlertX returned an incomplete inventory record.")
            mac = row.get("devMac", row.get("devMAC"))
            ip_fields = ("devLastIP", "devIP", "devPrimaryIPv4", "devPrimaryIPv6")
            if (not isinstance(mac, str) or not any(key in row for key in ip_fields)
                    or ("devPresentLastScan" not in row and "devStatus" not in row)
                    or any(row.get(key) is not None and not isinstance(row[key], str)
                           for key in (*ip_fields, "devStatus"))
                    or (row.get("devPresentLastScan") is not None
                        and (type(row["devPresentLastScan"]) not in (int, bool)
                             or row["devPresentLastScan"] not in (0, 1)))):
                raise AvailabilityError("NetAlertX returned an incomplete or invalid inventory record.")
            try:
                mac = mac_address(mac)
            except ValueError:
                # NetAlertX includes synthetic records such as "Internet".
                mac = ""
            self.devices.append(Device(mac, inventory_result(row)))
            if mac:
                self.by_mac[mac].add(index)
            for key in ip_fields:
                ip = inventory_ip(row.get(key))
                if ip:
                    self.by_ip[ip].add(index)

    def match(self, host, mac=""):
        if mac:
            matches = self.by_mac.get(mac, set())
        else:
            matches = set().union(*(self.by_ip.get(inventory_ip(ip), ()) for ip in resolve(host)))
        if not matches:
            identity = "configured MAC" if mac else "exact IP address"
            raise AvailabilityError(f"No NetAlertX device matches the {identity}.")
        if len(matches) != 1:
            raise AvailabilityError("Multiple NetAlertX devices match. Enter the machine's MAC manually.")
        device = self.devices[next(iter(matches))]
        if not device.mac:
            raise AvailabilityError("The matching NetAlertX device has no valid MAC address.")
        if len(self.by_mac[device.mac]) != 1:
            raise AvailabilityError("The matching MAC appears more than once in NetAlertX.")
        return device


@dataclass(frozen=True)
class Snapshot:
    inventory: Inventory | None
    error: str = ""
    tick: float = field(default_factory=monotonic)
    timestamp: float = field(default_factory=time)


class InventoryCache:
    def __init__(self):
        self.lock = Lock()
        self.entries = {}

    def load(self, url, token, *, age, job=None):
        if not url or not token:
            return Snapshot(None, "Configure the NetAlertX API URL and bearer token in Settings.")
        if not self.lock.acquire(timeout=FETCH_TIMEOUT + 1):
            return Snapshot(None, "A NetAlertX inventory request is already in progress. Try again shortly.")
        try:
            saved = job is not None
            key = job.generation if saved else (url, hashlib.sha256(token.encode()).digest())
            entry = self.entries.get(saved)
            if entry and entry[0] == key:
                last = entry[1]
                freshness = age if last.inventory is not None else 1
                if monotonic() - last.tick < freshness:
                    return last
            try:
                result = Snapshot(Inventory(io_call("fetch", url, timeout=FETCH_TIMEOUT, token=token)))
            except AvailabilityError as error:
                result = Snapshot(None, str(error))
            self.entries[saved] = key, result
            return result
        finally:
            self.lock.release()


@dataclass(eq=False, repr=False, frozen=True)
class Job:
    interval: int
    url: str = ""
    token: str = ""
    generation: object = field(default_factory=object)

    def key(self):
        return self.interval, self.url, self.token


@dataclass
class Observation:
    result: Result
    tick: float
    observed_at: float | None
    checked_at: float


@dataclass(eq=False)
class Watch:
    host: str
    mac: str = ""
    observation: Observation | None = None

    def identity(self):
        return self.host, self.mac


def indicator(rdp_state, sources):
    if rdp_state == "connected":
        return "connected"
    if rdp_state in {"connecting", "disconnecting"}:
        return rdp_state
    states = [source["state"] for source in sources.values()]
    if "online" in states:
        return "online"
    if states and all(state == "offline" for state in states):
        return "offline"
    return "unknown"


class Availability:
    def __init__(self, storage):
        self.storage = storage
        self.condition = Condition()
        self.cache = InventoryCache()
        self.stopped = False
        self.jobs = {}
        self.watches = {"ping": {}, "netalertx": {}}
        self.inventory_error = ""
        self.reload()
        self.workers = [Thread(target=self.run, args=(source,), name=f"availability-{source}", daemon=True)
                        for source in self.watches]
        for worker in self.workers:
            worker.start()

    @contextmanager
    def change(self):
        # Keep configuration writes and conditional MAC population ordered against each other.
        with self.condition:
            yield
            self.reload()

    def replace_configuration(self, configuration):
        with self.condition:
            monitoring = self.storage.replace_configuration(configuration)
            # A restore can reuse IDs, hosts and settings. Reject results from all earlier jobs.
            self.reload(monitoring, replaced=True)

    def reload(self, monitoring=None, *, replaced=False):
        with self.condition:
            config, targets = monitoring if monitoring is not None else self.storage.monitoring_configuration()
            jobs = {
                "ping": Job(config["ping_interval"]),
                "netalertx": Job(config["netalertx_interval"], config["netalertx_url"], config["netalertx_token"]),
            }
            for source, job in jobs.items():
                old_job = self.jobs.get(source)
                same_job = not replaced and old_job is not None and old_job.key() == job.key()
                if not same_job:
                    self.jobs[source] = job
                    if source == "netalertx":
                        self.inventory_error = ""
                previous = self.watches[source] if same_job else {}
                updated = {}
                for target in targets:
                    if target[f"monitor_{source}"]:
                        target_id = target["id"]
                        watch = Watch(target["host"], target["mac_address"] if source == "netalertx" else "")
                        old_watch = previous.get(target_id)
                        updated[target_id] = old_watch if old_watch and old_watch.identity() == watch.identity() else watch
                self.watches[source] = updated
            self.condition.notify_all()

    def close(self):
        with self.condition:
            self.stopped = True
            self.condition.notify_all()
        for worker in self.workers:
            worker.join()

    def manual_inventory(self, data=None):
        with self.condition:
            job = self.jobs["netalertx"]
        if data is None:
            url, token = job.url, job.token
        else:
            url, token = api_credentials(data, job.url, job.token)
        saved = (url, token) == (job.url, job.token)
        age = job.interval if data is None else 1
        snapshot = self.cache.load(url, token, age=age, job=job if saved else None)
        if snapshot.inventory is None:
            raise AvailabilityError(snapshot.error)
        with self.condition:
            if saved and self.jobs["netalertx"] is not job:
                raise AvailabilityError("NetAlertX settings changed. Try again.")
        return snapshot.inventory

    def retrieve_mac(self, host):
        with self.condition:
            job = self.jobs["netalertx"]
        mac = self.manual_inventory().match(host).mac
        with self.condition:
            if self.jobs["netalertx"] is not job:
                raise AvailabilityError("NetAlertX settings changed. Try again.")
        return mac

    def status(self, target):
        sources = {}
        with self.condition:
            for source, job in self.jobs.items():
                if not target[f"monitor_{source}"]:
                    continue
                watch = self.watches[source].get(target["id"])
                observation = watch.observation if watch else None
                if observation is None:
                    incomplete = source == "netalertx" and not (job.url and job.token)
                    reason = "Set the NetAlertX API URL and token in Settings." if incomplete else "Waiting for a check."
                    sources[source] = {"state": "unknown", "reason": reason}
                    continue
                expired = monotonic() - observation.tick > 2 * job.interval + STALE_GRACE
                sources[source] = {
                    "state": "unknown" if expired else observation.result.state,
                    "reason": "Last check has expired." if expired else observation.result.reason,
                    "observed_at": observation.observed_at,
                    "checked_at": observation.checked_at,
                }
        return {"indicator": indicator(target["state"], sources), "sources": sources}

    def run(self, source):
        previous_job = None
        due = 0
        with ThreadPoolExecutor(max_workers=CONCURRENCY, thread_name_prefix=source) as pool:
            while True:
                with self.condition:
                    if self.stopped:
                        return
                    job = self.jobs[source]
                    if job is not previous_job:
                        due = 0
                        previous_job = job
                    if not self.watches[source] or (source == "netalertx" and not (job.url and job.token)):
                        due = 0
                        self.condition.wait()
                        continue
                    delay = due - monotonic()
                    if delay > 0:
                        self.condition.wait(delay)
                        continue
                    watches = iter(self.watches[source].items())
                    due = monotonic() + job.interval
                netalertx_due = self.check_batch(source, job, watches, pool)
                if netalertx_due is not None:
                    due = netalertx_due

    def check_batch(self, source, job, watches, pool):
        snapshot = None
        if source == "netalertx":
            snapshot = self.cache.load(job.url, job.token, age=job.interval, job=job)
            with self.condition:
                if self.stopped or self.jobs[source] is not job:
                    return
                if snapshot.error != self.inventory_error:
                    if snapshot.error:
                        LOG.warning("NetAlertX availability check failed. %s", snapshot.error)
                    else:
                        LOG.info("NetAlertX availability check recovered.")
                    self.inventory_error = snapshot.error
        while batch := list(islice(watches, CONCURRENCY)):
            with self.condition:
                if self.stopped or self.jobs[source] is not job:
                    return
                batch = [(key, watch) for key, watch in batch if self.watches[source].get(key) is watch]
            for item, result in zip(batch, pool.map(lambda item: self.check(item[1], snapshot), batch)):
                target_id, watch = item
                self.record(source, job, target_id, watch, *result)
        if snapshot is not None:
            return snapshot.tick + job.interval

    @staticmethod
    def check(watch, snapshot):
        if snapshot is None:
            result = ping(watch.host)
            return result, monotonic(), time(), ""
        if snapshot.inventory is None:
            return Result("unknown", snapshot.error, True), snapshot.tick, snapshot.timestamp, ""
        try:
            device = snapshot.inventory.match(watch.host, watch.mac)
            return device.result, snapshot.tick, snapshot.timestamp, device.mac
        except AvailabilityError as error:
            return Result("unknown", str(error)), snapshot.tick, snapshot.timestamp, ""

    def record(self, source, job, target_id, watch, result, tick, timestamp, mac):
        with self.condition:
            if self.stopped or self.jobs[source] is not job or self.watches[source].get(target_id) is not watch:
                return
            previous = watch.observation
            if source == "netalertx" and mac and not watch.mac:
                try:
                    if not self.storage.populate_mac(target_id, watch.host, mac):
                        return
                except sqlite3.Error:
                    result = Result("unknown", "Could not save the matching MAC address.", True)
                else:
                    watch.mac = mac
                    LOG.info("Populated NetAlertX MAC for target #%s.", target_id)
            if source == "ping" and result.error:
                if not previous or not previous.result.error or previous.result.reason != result.reason:
                    LOG.warning("Ping availability check failed for target #%s. %s", target_id, result.reason)
            elif source == "ping" and previous and previous.result.error:
                LOG.info("Ping availability check recovered for target #%s.", target_id)
            observed = timestamp if result.state != "unknown" else previous.observed_at if previous else None
            watch.observation = Observation(result, tick, observed, timestamp)
