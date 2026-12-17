"""Observe existing mailbox and write boundaries without retaining email content."""
from collections import Counter
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import re
from datetime import timezone
import uuid

from src.workflow_observability import CURRENT, OBSERVED_POSTING_SOURCES, SOURCES, observe


@dataclass(frozen=True)
class ParserDiagnostics:
    classification: str = "unclassified"
    identifiable_cards: int | None = None
    required_field_rejections: int | None = None


class Route:
    def __init__(self, run, config, parser):
        self.run = run
        source = config["source_id"]
        folder = config["mailbox_folder"]
        account = run.token("account",config.get("username_env","YAHOO_EMAIL"))
        self.id = run.token("route",account,folder,source)
        self.source = source
        self.status = "started"
        self.scan = {}
        self.headers = Counter()
        self.server_metadata = {}
        self.uids = Counter()
        self.message_id = None
        self.diagnostics = ParserDiagnostics()
        label = folder if any(folder.casefold()=="jobs/"+s for s in SOURCES) else run.token("folder",account,folder)
        run.event("route_started",route=self.id,source=source if source in SOURCES else "other",
                  account=account,folder=label,metrics=dict(enabled=int(config.get("enabled",True)),
                  parser_available=int(parser)))

    def metric(self, **metrics):
        self.scan.update(metrics)
        self.run.event("route_scan",route=self.id,metrics=metrics)

    def progress(self, status):
        self.status = status

    def fetched_metadata(self, mailbox, sequence, response, by_uid=False):
        # Inspect already-received protocol data. No IMAP command or state change.
        # P15: a UID FETCH response begins with the SEQUENCE number; it is matched
        # on its UID attribute instead.
        if not isinstance(response, bytes):
            return
        envelope = re.match(rb"([1-9][0-9]*) \(", response)
        if not envelope or (not by_uid and envelope[1] != sequence):
            return
        from src.connectors.yahoo_imap import response_attributes
        attributes = response_attributes(response)
        uid_values = [value for name, value in zip(attributes, attributes[1:]) if name.upper() == b"UID"]
        if by_uid and uid_values != [sequence]:
            return
        validity = getattr(mailbox, "untagged_responses", {}).get("UIDVALIDITY") or []
        uid = None
        if (len(uid_values) == len(validity) == 1
                and all(isinstance(value, bytes) and re.fullmatch(rb"[1-9][0-9]*", value)
                        for value in (validity[0], uid_values[0]))):
            uid = (validity[0].decode("ascii"), uid_values[0].decode("ascii"))
        dates = [value for name, value in zip(attributes, attributes[1:]) if name.upper() == b"INTERNALDATE"]
        delivery = None
        if len(dates) == 1 and re.fullmatch(
            rb'"[ 0-9][0-9]-[A-Za-z]{3}-[0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2} [+-][0-9]{4}"', dates[0]
        ):
            try:
                stamp = parsedate_to_datetime(dates[0][1:-1].decode("ascii"))
                if stamp.tzinfo is not None:
                    delivery = stamp.astimezone(timezone.utc).isoformat()
            except (ValueError, OverflowError):
                pass
        self.server_metadata[sequence.decode("ascii")] = (uid, delivery)

    def prepare(self, messages):
        self.headers = Counter(m.get("email_message_id") for m in messages)
        self.uids = Counter(self.server_metadata.get(m.get("message_id"), (None, None))[0]
                            for m in messages)

    def begin(self,m):
        header = m.get("email_message_id") or ""
        stable = self.headers[header] == 1 and re.fullmatch(r"<[\w.%+~-]+@[\w.-]+>",header,re.ASCII)
        uid, delivery = self.server_metadata.get(m.get("message_id"),(None,None))
        account = str(m.get("mailbox_account") or "").casefold()
        # Independent delivery identity for union rollups, never a change to
        # route-scoped message, database or processed-marker identity.
        cross_route = (self.run.token("delivery", account or self.run.routes[self.id]["account"], header)
                       if stable else None)
        basis = "run_local"
        if uid and self.uids[uid] == 1:
            basis = "scoped_uid"
            self.message_id = self.run.token("uid",self.id,account,*uid)
        elif stable:
            basis = "scoped_header"
            self.message_id = self.run.token("message",self.id,account,header)
            if self.message_id in self.run.messages:
                stable = False
        if basis != "scoped_uid" and not stable:
            basis = "run_local"
            self.message_id = self.run.token("ordinal", self.run.id, uuid.uuid4().hex)
        self.diagnostics = ParserDiagnostics()
        sender = None
        try:
            dt = parsedate_to_datetime(m.get("date",""))
            if dt.tzinfo is not None:
                sender = dt.isoformat()
        except (ValueError,TypeError,OverflowError):
            pass
        self.run.event("message_started",route=self.id,message=self.message_id,basis=basis,sender_date=sender,
                       delivery_date=delivery, **({"delivery":cross_route} if cross_route else {}))
        self.message("started", examined=1, delivery_known=int(delivery is not None),
                     uid_bound=int(basis == "scoped_uid"))

    def message(self,status,**metrics):
        self.run.event("message_outcome",route=self.id,message=self.message_id,outcome=status,metrics=metrics,
                       classification=self.diagnostics.classification,cards=self.diagnostics.identifiable_cards,
                       rejections=self.diagnostics.required_field_rejections)

    def diagnose(self, parser, message, jobs):
        # Opt-in parsers can supply independent evidence from the original parse.
        # No source adapter is required to implement this capability.
        method = getattr(parser, "observability_diagnostics", None)
        if method is not None:
            result = method(message, jobs)
            if isinstance(result, ParserDiagnostics):
                self.diagnostics = result

    def parsed(self,jobs):
        from src.parsers.jobright import extract_source_job_id
        from src.repositories.recommendation_repository import _source_posting_locator
        from urllib.parse import urlsplit
        both = company = title = location = ids = urls = 0
        for row in jobs:
            c = bool((row.get("company_name") or "").strip())
            t = bool((row.get("title") or "").strip())
            company += c
            title += t
            both += c and t
            location += bool((row.get("location") or "").strip())
            if self.source in {"linkedin", "glassdoor"}:
                try:
                    url = str(row.get("apply_url") or "")
                    host = urlsplit(url).hostname or ""
                    domain = self.source + ".com"
                    locator = _source_posting_locator(url) if host==domain or host.endswith("."+domain) else ""
                    if locator:
                        from src.parsers import linkedin, glassdoor
                        key = (linkedin if self.source=="linkedin" else glassdoor).extract_source_job_id(url)
                        urls += 1
                        ids += bool(key and key==str(row.get("source_job_id")))
                except ValueError:
                    pass
            elif self.source == "jobright":
                key = extract_source_job_id(str(row.get("apply_url") or ""))
                ids += bool(key and key == row.get("source_job_id"))
                urls += bool(key)
        extra = dict(native_id=ids,specific_url=urls) if self.source in OBSERVED_POSTING_SOURCES else {}
        self.message("positive",positive=1,returned=len(jobs),handed_off=len(jobs),
                     company=company,title=title,both=both,location=location,**extra)

    def row(self, outcome, key):
        if self.run.health != "available":
            return
        record = self.run.token("record", key)
        owner = (self.id, self.message_id)
        proven = self.run.owners.get(key) == owner
        metrics = {outcome: 1}
        if outcome == "existing":
            metrics["existing_linked" if proven else "existing_untraceable"] = 1
        self.run.event("observation_checkpoint", route=self.id, message=self.message_id,
                       record=record, metrics=metrics)
        if self.run.health != "available":
            return
        if outcome == "committed":
            self.run.owners[key] = owner
        if outcome == "committed" or (outcome == "existing" and proven):
            self.run.links.setdefault(key, set()).add(self.message_id)

    def finish(self,status=None):
        counts = self.run.routes[self.id]["metrics"]
        if status is None:
            status = self.status
            if status == "completed":
                # P15: one unreadable message no longer fails its folder; any
                # retrieval, MIME or parser failure still marks the folder partial.
                if (counts.get("parser_exceptions") or counts.get("fetch_failures")
                        or counts.get("mime_failures") or counts.get("incomplete")):
                    status = "partial"
                elif self.scan.get("matches")==0:
                    status = "empty_search"
                elif (counts.get("selected", 0) > 0 and
                      counts.get("examined") == counts.get("marker_hits") == counts["selected"]):
                    status = "limited_all_processed" if counts.get("outside_limit") else "all_processed"
        self.run.event("route_finished",route=self.id,outcome=status)


def route_for(config, parser):
    run = CURRENT.get()
    if run is not None and run.health == "available":
        return observe(Route,run,config,parser)


def notify(route, method, *args, **kwargs):
    if route is not None:
        observe(getattr(route,method),*args,**kwargs)
