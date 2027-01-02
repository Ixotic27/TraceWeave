"""Bounded format parsing, explicit mappings, validation, and raw-byte retention.

This is a demonstrator, not an OCSF conformance or universal parsing claim.
"""
import base64
import csv
import hashlib
import ipaddress
import io
import json
import math
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree as ET
from .adapters import pfsense_record, profile_for, profile_value
from .diagnostics import diagnose
from .learning import propose

TARGETS = ("src_ip", "dst_ip", "src_port", "dst_port", "action", "timestamp", "protocol")
REQUIRED = ("src_ip", "dst_ip", "action")
ALIASES = {
    "src_ip": ("src", "srcip", "sourceip", "src_ip", "source_ip"),
    "dst_ip": ("dst", "dstip", "destinationip", "dst_ip", "destination_ip"),
    "src_port": ("spt", "srcport", "src_port"),
    "dst_port": ("dpt", "dstport", "dst_port"),
    "action": ("action", "act", "verdict"),
    "timestamp": ("timestamp", "time", "eventtime"),
    "protocol": ("protocol", "proto"),
}
ACTION = {"allow": "allow", "accept": "allow", "permit": "allow", "deny": "deny", "drop": "deny", "block": "deny", "reject": "deny"}
KV = re.compile(r'([A-Za-z_][\w.\-]*)\s*=\s*("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[^\s]+)')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def pairs_unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate field: {key}")
        result[key] = value
    return result


def reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def parse_json_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JSON number is outside the supported finite range")
    return number


def flatten(value, prefix=""):
    result = {}
    if not isinstance(value, dict):
        raise ValueError("JSON root must be an object")
    for key, val in value.items():
        # JSON Pointer preserves dots, slashes, and nesting without collisions.
        path = prefix + "/" + key.replace("~", "~0").replace("/", "~1")
        if isinstance(val, dict) and val:
            result.update(flatten(val, path))
        else:
            result[path] = val
    return result


def parse_record(raw, parse_context=None):
    decoded = raw.decode("utf-8-sig", errors="strict")
    if not decoded.strip():
        raise ValueError("Empty record retained as raw evidence")
    if len(raw) > 65536:
        raise ValueError("Record exceeds 64 KiB parser limit")
    if parse_context is not None:
        if not isinstance(parse_context, dict) or parse_context.get("format") != "CSV":
            raise ValueError("Invalid CSV parsing context")
        header = parse_context.get("header")
        if not isinstance(header, list) or not header or not all(isinstance(key, str) for key in header):
            raise ValueError("Invalid CSV parsing context")
        rows = list(csv.reader(io.StringIO(decoded, newline=""), strict=True))
        if len(rows) != 1 or len(rows[0]) != len(header):
            raise ValueError("CSV record does not match its header")
        return "CSV", pairs_unique(zip(header, rows[0]))
    text = decoded.strip()
    if "filterlog" in text:
        parsed = pfsense_record(text)
        if parsed:
            return parsed
    if text.startswith("{"):
        fields = flatten(json.loads(text, object_pairs_hook=pairs_unique, parse_constant=reject_json_constant, parse_float=parse_json_float))
        return "JSON", fields
    if text.startswith("<") and not re.match(r"^<\d{1,3}>", text):
        if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text):
            raise ValueError("XML declarations with entities or DTD are unsupported")
        root = ET.fromstring(text)
        if any(list(child) or child.attrib for child in root) or root.attrib:
            raise ValueError("Only flat XML element records are supported")
        return "XML", pairs_unique([(child.tag, child.text or "") for child in root])
    fmt = "KV"
    if text.startswith("CEF:"):
        parts = re.split(r"(?<!\\)\|", text, maxsplit=7)
        if len(parts) != 8:
            raise ValueError("CEF header must contain seven separators")
        text, fmt = parts[-1], "CEF"
    elif text.startswith("LEEF:"):
        parts = text.split("|", 5)
        if len(parts) != 6 or parts[0] != "LEEF:1.0":
            raise ValueError("Only LEEF 1.0 tab-delimited extensions are supported")
        # LEEF values can contain spaces. Tabs, not spaces, delimit fields.
        pairs = []
        for token in parts[-1].split("\t"):
            if "=" not in token:
                raise ValueError("Invalid LEEF attribute")
            pairs.append(token.split("=", 1))
        return "LEEF", pairs_unique(pairs)
    elif re.match(r"^<\d{1,3}>", text):
        fmt = "Syslog/KV"
    elif "," in text and "\n" in text:
        rows = list(csv.reader(io.StringIO(text)))
        if len(rows) != 2 or len(rows[0]) != len(rows[1]):
            raise ValueError("CSV record requires one header and one data row")
        return "CSV", pairs_unique(list(zip(rows[0], rows[1])))
    matches = list(KV.finditer(text))
    if not matches:
        return "Text", {"message": text}
    # A syslog envelope may precede the payload. Other unmatched text is unsafe.
    cursor = matches[0].start() if fmt == "Syslog/KV" else 0
    pairs = []
    for m in matches:
        if text[cursor:m.start()].strip():
            raise ValueError("Unparsed text between fields; use quoted values")
        value = m.group(2)
        if value.startswith('"'):
            value = json.loads(value)
        elif value.startswith("'"):
            value = value[1:-1]
        pairs.append((m.group(1), value))
        cursor = m.end()
    if text[cursor:].strip():
        raise ValueError("Unparsed trailing text")
    return fmt, pairs_unique(pairs)


def kind(value):
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, (list, dict)):
        return "complex"
    return "null" if value is None else "string"


def fingerprint(fmt, fields):
    structure = [fmt, sorted((k, kind(v)) for k, v in fields.items())]
    return digest(json.dumps(structure, separators=(",", ":")).encode())[:16]


def suggest(fields):
    result = {}
    for target, aliases in ALIASES.items():
        candidates = [k for k in fields if k.lstrip("/").lower() in aliases]
        if len(candidates) == 1:
            result[candidates[0]] = target
    return result


def convert(target, value):
    if isinstance(value, (bool, list, dict)) or value is None:
        raise ValueError(f"{target}: unsupported value type")
    text = str(value).strip()
    if target.endswith("_ip"):
        return str(ipaddress.ip_address(text))
    if target.endswith("_port"):
        if not re.fullmatch(r"\d{1,5}", text) or not 0 <= int(text) <= 65535:
            raise ValueError(f"{target}: port outside 0..65535")
        return int(text)
    if target == "action":
        if text.lower() not in ACTION:
            raise ValueError("action: unknown vocabulary; explicit adapter required")
        return ACTION[text.lower()]
    if target == "timestamp":
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ValueError("timestamp: timezone is required")
        return dt.astimezone(timezone.utc).isoformat()
    if target == "protocol":
        known = {"6": "tcp", "17": "udp", "1": "icmp", "58": "icmpv6"}
        text = known.get(text, text.lower())
        if text not in ("tcp", "udp", "icmp", "icmpv6"):
            raise ValueError("protocol: unknown protocol")
        return text
    raise ValueError("Unsupported target")


def normalize(fields, mapping, profile=None):
    canonical, lineage, errors = {}, {}, []
    for source, target in mapping.items():
        if source not in fields:
            errors.append(f"Missing source field: {source}")
            continue
        try:
            adapted, transform = profile_value(profile, source, target, fields[source]) if profile else (fields[source], None)
            value = adapted if transform == "fortigate-epoch/1" else convert(target, adapted)
            if target in canonical:
                errors.append(f"Ambiguous mapping: multiple fields target {target}")
            canonical[target] = value
            lineage[target] = {"selector": source, "original_value": fields[source], "transform": transform or "validate-and-normalize/1"}
        except (ValueError, TypeError, OverflowError) as exc:
            errors.append(str(exc))
    for field in profile["required"] if profile else REQUIRED:
        if field not in canonical:
            errors.append(f"Required field unavailable: {field}")
    extras = {k: v for k, v in fields.items() if k not in mapping}
    return canonical, lineage, extras, errors


class Engine:
    def __init__(self, path=":memory:", use_model=True):
        self.use_model = use_model
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, source TEXT NOT NULL, raw BLOB NOT NULL, sha256 TEXT NOT NULL, created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS contracts(source TEXT NOT NULL, fingerprint TEXT NOT NULL, version INTEGER NOT NULL, mapping TEXT NOT NULL, active INTEGER NOT NULL, PRIMARY KEY(source,fingerprint,version));
        CREATE TABLE IF NOT EXISTS results(id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL, revision INTEGER NOT NULL, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, at TEXT NOT NULL, action TEXT NOT NULL, details TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS live_ingest_sources(source_id TEXT PRIMARY KEY, source_name TEXT NOT NULL, checkpoint TEXT, updated TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS live_ingest_receipts(source_id TEXT NOT NULL, record_key TEXT NOT NULL, event_id INTEGER NOT NULL, checkpoint TEXT NOT NULL, raw_sha256 TEXT NOT NULL, PRIMARY KEY(source_id,record_key));
        CREATE TABLE IF NOT EXISTS live_source_configs(source_id TEXT PRIMARY KEY, kind TEXT NOT NULL, config TEXT NOT NULL, updated TEXT NOT NULL);
        """)

    def close(self):
        self.db.close()

    def clear(self):
        workspace_id = None
        with self.db:
            tables = {
                row[0] for row in self.db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            for table in ("results", "events", "contracts", "audit", "operations", "cloud_receipts", "live_ingest_receipts", "live_ingest_sources", "live_source_configs"):
                if table in tables:
                    self.db.execute(f"DELETE FROM {table}")
            if "cloud_settings" in tables:
                workspace_id = str(uuid.uuid4())
                self.db.execute(
                    "UPDATE cloud_settings SET value=? WHERE key='workspace_id'",
                    (workspace_id,),
                )
        return workspace_id

    def audit(self, action, details):
        self.db.execute("INSERT INTO audit(at,action,details) VALUES(?,?,?)", (now(), action, json.dumps(details)))

    def ingest(self, source, raw):
        return self.ingest_many(source, (raw,))[0]

    def ingest_many(self, source, records, parse_context=None):
        if not isinstance(source, str) or not source.strip() or len(source) > 100:
            raise ValueError("Source must be 1..100 characters")
        records = list(records)
        if not records:
            raise ValueError("At least one record is required")
        if any(not isinstance(raw, (bytes, bytearray, memoryview)) for raw in records):
            raise TypeError("Records must be bytes-like")
        records = [bytes(raw) for raw in records]
        if any(len(raw) > 262144 for raw in records):
            raise ValueError("Record exceeds 256 KiB raw-storage limit")
        results = []
        with self.db:
            for raw in records:
                cur = self.db.execute("INSERT INTO events(source,raw,sha256,created) VALUES(?,?,?,?)", (source, raw, digest(raw), now()))
                if parse_context is None:
                    results.append(self.process(cur.lastrowid))
                else:
                    results.append(self.process(cur.lastrowid, parse_context))
        return results

    def ingest_live(self, source_id, source, record_key, raw, checkpoint):
        if not isinstance(source_id, str) or not source_id.strip() or len(source_id) > 128:
            raise ValueError("Live source ID must be 1..128 characters")
        if not isinstance(record_key, str) or not record_key.strip() or len(record_key) > 256:
            raise ValueError("Live record key must be 1..256 characters")
        if not isinstance(source, str) or not source.strip() or source != source.strip() or len(source) > 100:
            raise ValueError("Source must be 1..100 characters")
        if not isinstance(raw, (bytes, bytearray, memoryview)):
            raise TypeError("Records must be bytes-like")
        raw = bytes(raw)
        if not raw or len(raw) > 262144:
            raise ValueError("Live record must be 1 byte to 256 KiB")
        checkpoint_json = json.dumps(checkpoint, separators=(",", ":"), allow_nan=False)
        if len(checkpoint_json.encode("utf-8")) > 8192:
            raise ValueError("Live source checkpoint exceeds 8 KiB")

        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO live_ingest_sources(source_id,source_name,checkpoint,updated) VALUES(?,?,NULL,?)",
                (source_id, source, now()),
            )
            registered = self.db.execute(
                "SELECT source_name FROM live_ingest_sources WHERE source_id=?",
                (source_id,),
            ).fetchone()
            if registered["source_name"] != source:
                raise ValueError("Live source ID is already registered with a different source name")

            receipt = self.db.execute(
                "SELECT event_id,checkpoint,raw_sha256 FROM live_ingest_receipts WHERE source_id=? AND record_key=?",
                (source_id, record_key),
            ).fetchone()
            if receipt:
                if receipt["checkpoint"] != checkpoint_json:
                    raise ValueError("Live record key was reused with a different checkpoint")
                if receipt["raw_sha256"] != digest(raw):
                    raise ValueError("Live record key was reused with different record bytes")
                return None, True

            cur = self.db.execute(
                "INSERT INTO events(source,raw,sha256,created) VALUES(?,?,?,?)",
                (source, raw, digest(raw), now()),
            )
            result = self.process(cur.lastrowid)
            self.db.execute(
                "INSERT INTO live_ingest_receipts(source_id,record_key,event_id,checkpoint,raw_sha256) VALUES(?,?,?,?,?)",
                (source_id, record_key, cur.lastrowid, checkpoint_json, digest(raw)),
            )
            self.db.execute(
                "UPDATE live_ingest_sources SET checkpoint=?,updated=? WHERE source_id=?",
                (checkpoint_json, now(), source_id),
            )
        return result, False

    def initialize_live_source(self, source_id, source, checkpoint):
        if not isinstance(source_id, str) or not source_id.strip() or len(source_id) > 128:
            raise ValueError("Live source ID must be 1..128 characters")
        if not isinstance(source, str) or not source.strip() or source != source.strip() or len(source) > 100:
            raise ValueError("Source must be 1..100 characters")
        checkpoint_json = json.dumps(checkpoint, separators=(",", ":"), allow_nan=False)
        if len(checkpoint_json.encode("utf-8")) > 8192:
            raise ValueError("Live source checkpoint exceeds 8 KiB")
        with self.db:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO live_ingest_sources(source_id,source_name,checkpoint,updated) VALUES(?,?,?,?)",
                (source_id, source, checkpoint_json, now()),
            )
            row = self.db.execute(
                "SELECT source_name FROM live_ingest_sources WHERE source_id=?",
                (source_id,),
            ).fetchone()
            if row["source_name"] != source:
                raise ValueError("Live source ID is already registered with a different source name")
            if cursor.rowcount:
                self.audit(
                    "live_source_initialized",
                    {
                        "source_id": source_id,
                        "source_name": source,
                        "checkpoint_kind": checkpoint.get("kind") if isinstance(checkpoint, dict) else None,
                        "initial_offset": checkpoint.get("offset") if isinstance(checkpoint, dict) else None,
                    },
                )
        return self.live_source_state(source_id)

    def rebase_live_source(self, source_id, source, expected_checkpoint, checkpoint):
        if not isinstance(source_id, str) or not source_id.strip() or len(source_id) > 128:
            raise ValueError("Live source ID must be 1..128 characters")
        if not isinstance(source, str) or not source.strip() or source != source.strip() or len(source) > 100:
            raise ValueError("Source must be 1..100 characters")
        expected_json = json.dumps(expected_checkpoint, separators=(",", ":"), allow_nan=False)
        checkpoint_json = json.dumps(checkpoint, separators=(",", ":"), allow_nan=False)
        if max(len(expected_json.encode("utf-8")), len(checkpoint_json.encode("utf-8"))) > 8192:
            raise ValueError("Live source checkpoint exceeds 8 KiB")
        with self.db:
            row = self.db.execute(
                "SELECT source_name,checkpoint FROM live_ingest_sources WHERE source_id=?",
                (source_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Live source is not initialized")
            if row["source_name"] != source:
                raise ValueError("Live source ID is already registered with a different source name")
            if row["checkpoint"] != expected_json:
                raise RuntimeError("Live source checkpoint changed; reload it before rebasing")
            self.db.execute(
                "UPDATE live_ingest_sources SET checkpoint=?,updated=? WHERE source_id=?",
                (checkpoint_json, now(), source_id),
            )
            previous = json.loads(row["checkpoint"]) if row["checkpoint"] is not None else {}
            updated = json.loads(checkpoint_json)
            self.audit(
                "live_source_rebased",
                {
                    "source_id": source_id,
                    "old_offset": previous.get("offset"),
                    "new_offset": updated.get("offset"),
                    "old_generation": previous.get("generation"),
                    "new_generation": updated.get("generation"),
                },
            )
        return self.live_source_state(source_id)

    def live_source_state(self, source_id):
        if not isinstance(source_id, str) or not source_id.strip() or len(source_id) > 128:
            raise ValueError("Live source ID must be 1..128 characters")
        row = self.db.execute(
            "SELECT source_id,source_name,checkpoint,updated FROM live_ingest_sources WHERE source_id=?",
            (source_id,),
        ).fetchone()
        if row is None:
            return None
        state = dict(row)
        state["checkpoint"] = json.loads(state["checkpoint"]) if state["checkpoint"] is not None else None
        return state

    def save_live_source_config(self, source_id, kind, config):
        if not isinstance(source_id, str) or not source_id.strip() or len(source_id) > 128:
            raise ValueError("Live source ID must be 1..128 characters")
        if kind not in ("file", "tcp"):
            raise ValueError("Live source kind must be file or tcp")
        if not isinstance(config, dict) or not isinstance(config.get("source_name"), str):
            raise ValueError("Live source configuration must include a source name")
        if not config["source_name"].strip() or config["source_name"] != config["source_name"].strip():
            raise ValueError("Source name must be 1..100 characters")
        if len(config["source_name"]) > 100:
            raise ValueError("Source name must be 1..100 characters")
        config_json = json.dumps(config, separators=(",", ":"), allow_nan=False)
        if len(config_json.encode("utf-8")) > 8192:
            raise ValueError("Live source configuration exceeds 8 KiB")
        with self.db:
            prior = self.db.execute(
                "SELECT kind FROM live_source_configs WHERE source_id=?",
                (source_id,),
            ).fetchone()
            if prior and prior["kind"] != kind:
                raise ValueError("Live source ID is already configured for a different source kind")
            registered = self.db.execute(
                "SELECT source_name FROM live_ingest_sources WHERE source_id=?",
                (source_id,),
            ).fetchone()
            if registered and registered["source_name"] != config["source_name"]:
                raise ValueError("Live source ID is already registered with a different source name")
            self.db.execute(
                "INSERT OR REPLACE INTO live_source_configs(source_id,kind,config,updated) VALUES(?,?,?,?)",
                (source_id, kind, config_json, now()),
            )
        return {
            "source_id": source_id,
            "kind": kind,
            "config": config,
        }

    def live_source_configs(self):
        return [
            {
                "source_id": row["source_id"],
                "kind": row["kind"],
                "config": json.loads(row["config"]),
                "updated": row["updated"],
            }
            for row in self.db.execute(
                "SELECT source_id,kind,config,updated FROM live_source_configs ORDER BY source_id"
            )
        ]

    def process(self, event_id, parse_context=None):
        row = self.db.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
        raw = bytes(row["raw"])
        revision = self.db.execute("SELECT COUNT(*) FROM results WHERE event_id=?", (event_id,)).fetchone()[0] + 1
        result = {"id": event_id, "revision": revision, "source": row["source"], "raw_sha256": row["sha256"], "raw_base64": base64.b64encode(raw).decode(), "raw_text": raw.decode("utf-8", errors="replace"), "schema": "traceweave.network/0.1", "status": "quarantined", "format": "Unknown", "fingerprint": "", "fields": {}, "canonical": {}, "lineage": {}, "unmapped": {}, "errors": [], "suggested_mapping": {}, "contract_version": None, "diagnosis": None}
        if parse_context is not None:
            result["parse_context"] = parse_context
        if digest(raw) != row["sha256"]:
            result["errors"] = ["Raw evidence hash mismatch"]
        else:
            result["diagnosis"] = diagnose(raw)
            try:
                fmt, fields = parse_record(raw, parse_context)
                profile = profile_for(fmt, fields)
                fp = fingerprint(fmt if profile["id"] == "generic/1" else fmt + ":" + profile["id"] + ":" + profile["event_class"], fields)
                proposed = suggest(fields) if profile["id"] == "generic/1" else profile["mapping"]
                ai_evidence = []
                # Reviewed vendor semantics and existing aliases take precedence.
                if self.use_model and profile["id"] == "generic/1" and fmt != "Text":
                    additions, ai_evidence = propose(fields, proposed, convert)
                    proposed = {**proposed, **additions}
                result["ai_suggestions"] = ai_evidence
                result.update(format=fmt, fields=fields, fingerprint=fp, suggested_mapping=proposed, profile=profile, event_class=profile["event_class"], warnings=profile["warnings"])
                contract = self.db.execute("SELECT * FROM contracts WHERE source=? AND fingerprint=? AND active=1 ORDER BY version DESC LIMIT 1", (row["source"], fp)).fetchone()
                mapping = json.loads(contract["mapping"]) if contract else proposed
                if fmt == "Text" or profile["event_class"] == "application_log":
                    result.update(canonical={}, lineage={}, unmapped=fields, errors=[], status="parsed")
                else:
                    canonical, lineage, extras, errors = normalize(fields, mapping, profile)
                    result.update(canonical=canonical, lineage=lineage, unmapped=extras, errors=errors)
                    if contract:
                        result["contract_version"] = contract["version"]
                        if not errors:
                            result["status"] = "normalized"
                    else:
                        known = self.db.execute("SELECT 1 FROM contracts WHERE source=? LIMIT 1", (row["source"],)).fetchone()
                        result["status"] = "drift" if known else "needs_mapping"
                        result["errors"].insert(0, "Structure changed; review mapping before export" if known else "Review source mapping before export")
            except (ValueError, UnicodeError, ET.ParseError, RecursionError, csv.Error) as exc:
                result["errors"] = [str(exc)]
        for line in result["lineage"].values():
            line.update(raw_sha256=row["sha256"], contract_version=result["contract_version"])
        self.db.execute("INSERT INTO results(event_id,revision,payload) VALUES(?,?,?)", (event_id, revision, json.dumps(result)))
        return result

    def approve(self, source, fp, mapping):
        if not isinstance(mapping, dict) or not mapping or len(mapping) > len(TARGETS):
            raise ValueError("Supply a nonempty field mapping")
        if any(not isinstance(k, str) or not isinstance(v, str) or v not in TARGETS for k, v in mapping.items()):
            raise ValueError("Mapping uses an unsupported target")
        if len(set(mapping.values())) != len(mapping):
            raise ValueError("Each target may have only one source")
        rows = [r for r in self.latest() if r["source"] == source and r["fingerprint"] == fp]
        if not rows:
            raise ValueError("No matching records to validate")
        checks = []
        for row in rows:
            _, _, _, errors = normalize(row["fields"], mapping, row.get("profile"))
            checks.append({"id": row["id"], "valid": not errors, "errors": errors})
        if not any(check["valid"] for check in checks):
            raise ValueError("Mapping validates no records: " + "; ".join(checks[0]["errors"]))
        version = self.db.execute("SELECT COALESCE(MAX(version),0)+1 FROM contracts WHERE source=?", (source,)).fetchone()[0]
        with self.db:
            self.db.execute("UPDATE contracts SET active=0 WHERE source=? AND fingerprint=?", (source, fp))
            self.db.execute("INSERT INTO contracts VALUES(?,?,?,?,1)", (source, fp, version, json.dumps(mapping, sort_keys=True)))
            self.audit("mapping_approved", {"source": source, "fingerprint": fp, "version": version, "mapping": mapping, "validation": checks})
            replayed = [self.process(r["id"], r.get("parse_context")) for r in rows]
        return {"version": version, "validation": checks, "replayed": len(replayed), "normalized": sum(r["status"] == "normalized" for r in replayed)}

    def rollback(self, source, fp):
        versions = self.db.execute("SELECT * FROM contracts WHERE source=? AND fingerprint=? ORDER BY version DESC", (source, fp)).fetchall()
        active_index = next((i for i, r in enumerate(versions) if r["active"]), None)
        if active_index is None or active_index + 1 >= len(versions):
            raise ValueError("No earlier contract version for this structure")
        previous = versions[active_index + 1]
        with self.db:
            self.db.execute("UPDATE contracts SET active=0 WHERE source=? AND fingerprint=?", (source, fp))
            self.db.execute("UPDATE contracts SET active=1 WHERE source=? AND fingerprint=? AND version=?", (source, fp, previous["version"]))
            self.audit("mapping_rollback", {"source": source, "fingerprint": fp, "version": previous["version"]})
            rows = [r for r in self.latest() if r["source"] == source and r["fingerprint"] == fp]
            for row in rows:
                self.process(row["id"], row.get("parse_context"))
        return {"version": previous["version"], "replayed": len(rows)}

    def latest(self):
        rows = []
        for stored in self.db.execute("SELECT r.payload FROM results r JOIN (SELECT event_id,MAX(id) id FROM results GROUP BY event_id) x ON r.id=x.id ORDER BY r.event_id"):
            payload = json.loads(stored[0])
            # Blank separator lines are not events. Older uploads may contain
            # one from a pasted file, so keep them out of workspace counts too.
            if payload.get("raw_text", "").strip():
                rows.append(payload)
        return rows

    def history(self, event_id):
        rows = []
        for stored in self.db.execute("SELECT payload FROM results WHERE event_id=? ORDER BY revision", (event_id,)):
            payload = json.loads(stored[0])
            payload.pop("raw_text", None)
            payload.pop("raw_base64", None)
            rows.append(payload)
        return rows

    def detail(self, event_id):
        stored = self.db.execute("""
            SELECT r.payload
            FROM results r
            JOIN (SELECT event_id, MAX(id) id FROM results GROUP BY event_id) latest
              ON r.id = latest.id
            WHERE r.event_id=?
        """, (event_id,)).fetchone()
        if stored is None:
            return None
        payload = json.loads(stored[0])
        if not payload.get("raw_text", "").strip():
            return None
        return payload

    def verify(self):
        rows = self.db.execute("SELECT id,raw,sha256 FROM events").fetchall()
        meaningful = [r for r in rows if bytes(r["raw"]).strip()]
        failed = [r["id"] for r in meaningful if digest(bytes(r["raw"])) != r["sha256"]]
        return {"records": len(meaningful), "verified": len(meaningful) - len(failed), "failed": failed, "scope": "Local byte integrity, not proof of origin or tamper-proof storage"}

    def export(self, include_originals=False, reviewed_only=False):
        return list(self.export_rows(include_originals=include_originals, reviewed_only=reviewed_only))

    def export_rows(self, include_originals=False, reviewed_only=False):
        for stored in self.db.execute(
            "SELECT r.payload FROM results r "
            "JOIN (SELECT event_id,MAX(id) id FROM results GROUP BY event_id) x ON r.id=x.id "
            "ORDER BY r.event_id"
        ):
            row = json.loads(stored[0])
            if not row.get("raw_text", "").strip():
                continue
            if reviewed_only and row["status"] != "normalized":
                continue
            record = {
                "schema": "traceweave.record/1",
                "id": row["id"],
                "revision": row["revision"],
                "source": row["source"],
                "format": row["format"],
                "status": row["status"],
                "raw_sha256": row["raw_sha256"],
                "fields": row["fields"],
                "errors": row["errors"],
                "warnings": row.get("warnings", []),
            }
            if row["status"] == "normalized":
                record["normalized"] = row["canonical"]
                if row["lineage"]:
                    record["lineage"] = row["lineage"]
            if row.get("event_class"):
                record["event_class"] = row["event_class"]
            if row["contract_version"] is not None:
                record["contract_version"] = row["contract_version"]
            if row["suggested_mapping"] and row["status"] != "normalized":
                record["suggested_mapping"] = row["suggested_mapping"]
            if row.get("diagnosis"):
                record["diagnosis"] = row["diagnosis"]
            if include_originals:
                record["raw_text"] = row["raw_text"]
                record["raw_base64"] = row["raw_base64"]
            yield record

    def state(self, offset=0, limit=None, source=None, status=None, query=None):
        if type(offset) is not int or offset < 0:
            raise ValueError("Invalid pagination offset")
        if limit is not None:
            if type(limit) is not int or limit < 1 or limit > 100:
                raise ValueError("Limit must be between 1 and 100")
        if source is not None and not isinstance(source, str):
            raise ValueError("Invalid source filter")
        if status is not None and not isinstance(status, str):
            raise ValueError("Invalid status filter")
        if query is not None and not isinstance(query, str):
            raise ValueError("Invalid search query")

        source_filter = source.strip() if source is not None else ""
        status_filter = status.strip() if status is not None else ""
        query_filter = query.strip().lower() if query is not None else ""
        summaries = []
        counts = {name: 0 for name in ("normalized", "needs_mapping", "drift", "parsed", "quarantined")}
        source_stats = {}
        total = 0
        for stored in self.db.execute(
            "SELECT r.payload FROM results r "
            "JOIN (SELECT event_id,MAX(id) id FROM results GROUP BY event_id) x ON r.id=x.id "
            "ORDER BY r.event_id DESC"
        ):
            row = json.loads(stored[0])
            if not row.get("raw_text", "").strip():
                continue

            if row["status"] in counts:
                counts[row["status"]] += 1

            source_name = row["source"]
            stat = source_stats.setdefault(source_name, {
                "name": source_name,
                "count": 0,
                "normalized": 0,
                "review": 0,
                "formats": set(),
            })
            stat["count"] += 1
            stat["formats"].add(row["format"])
            if row["status"] == "normalized":
                stat["normalized"] += 1
            if row["status"] in ("needs_mapping", "drift"):
                stat["review"] += 1

            if source_filter and row["source"] != source_filter:
                continue
            if status_filter:
                if status_filter == "review":
                    if row["status"] not in ("needs_mapping", "drift"):
                        continue
                elif row["status"] != status_filter:
                    continue
            if query_filter:
                searchable = " ".join((row["source"], row["format"], json.dumps(row["fields"]), json.dumps(row["canonical"]))).lower()
                if query_filter not in searchable:
                    continue

            if total >= offset and (limit is None or len(summaries) < limit):
                summary = dict(row)
                summary.pop("raw_text", None)
                summary.pop("raw_base64", None)
                summaries.append(summary)
            total += 1

        for stat in source_stats.values():
            stat["formats"] = sorted(stat["formats"])

        raw_bytes = self.db.execute(
            "SELECT COALESCE(SUM(length(raw)),0) FROM events"
        ).fetchone()[0]
        review = counts["needs_mapping"] + counts["drift"]
        counts["review"] = review
        page_count = total if limit is None else (limit)
        return {
            "events": summaries,
            "counts": counts,
            "raw_bytes": raw_bytes,
            "audit": [dict(r) for r in self.db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 30")],
            "contracts": [dict(r) for r in self.db.execute("SELECT * FROM contracts ORDER BY source,version")],
            "targets": TARGETS,
            "sources": [source_stats[name] for name in sorted(source_stats)],
            "pagination": {
                "offset": offset,
                "limit": limit,
                "returned": len(summaries),
                "total": total,
                "page_count": page_count,
            },
        }
