"""One job board search: read the known boards, search for unknown ones, read, filter and save.

A site that fails, refuses or limits us is noted and left; the others go on. Everything read is
saved in parts, so a stopped run loses little and the next one continues.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from itertools import chain, zip_longest

from src import database
from src.ats_search import boards as sites
from src.ats_search import filters, page_text, settings as saved_settings, store
from src.ats_search.boards import Board
from src.ats_search.reader import BLOCKED, FAILED, MISSING, PAUSED, WHY, Reader, Unreadable
from src.ats_search.search import NAMES, PAGE_TEXT_OFF, Providers, SearchFailed, due
from src.enrichment import search_credits
from src.enrichment.host_pauses import RateLimitGuard, host_of
from src.enrichment.job_description import create_http_client

OFF = "Job board search was off"
NO_ROLES = "Job board search was skipped: the Roles box is empty"
CREDITS_GONE = "All search credits are used up. The searches that are left will be made in a later run."
NO_KEYS = "No Tavily or Serper key is set, so only the company boards the app already knows were read."
SEARCH_DOWN = "The search providers did not answer. The searches that are left will be made in a later run."
SAVE_EVERY = 25                     # boards or postings read between two saves


@dataclass
class Report:
    """Counts, site names and dates only."""
    status: str = "done"                                                  # "off", "no_roles" or "done"
    notes: list[str] = field(default_factory=list)
    credits: dict[str, int] = field(default_factory=dict)
    sites: dict[str, dict] = field(default_factory=dict)
    boards_read: int = 0
    jobs_changed: bool = False

    @property
    def lines(self) -> list[str]:
        if self.status != "done":
            return self.notes
        used = ", ".join(f"{NAMES[name]} {count}" for name, count in self.credits.items())
        total = Counter()
        for row in self.sites.values():
            total.update({name: row[name] for name in ("found", "new", "updated", "already")})
        return [f"Search credits used: {used}. Company boards read: {self.boards_read}. Jobs found: {total['found']}; "
                f"new: {total['new']}; updated: {total['updated']}; already in the app: {total['already']}", *self.notes]

    def data(self) -> dict:
        return dict(status=self.status, notes=self.notes, credits=self.credits, boards_read=self.boards_read,
                    sites=[dict(site=sites.SITES[key].name, **row) for key, row in self.sites.items()])


def _today() -> date:
    return datetime.now().astimezone().date()


def _in_turn(items, site_of) -> list:
    """One of each site in turn, so the pause between two requests to one host costs little."""
    groups = defaultdict(list)
    for item in items:
        groups[site_of(item)].append(item)
    return [item for item in chain.from_iterable(zip_longest(*groups.values())) if item is not None]


class _Run:
    def __init__(self, settings, reader, candidate, today, tell):
        self.settings, self.reader, self.candidate, self.today, self.tell = settings, reader, candidate, today, tell
        self.roles, self.now = settings.list("roles"), datetime.now(timezone.utc)
        self.seen: dict[str, set[str]] = defaultdict(set)              # site -> postings found in this run
        self.problems: dict[str, Counter] = defaultdict(Counter)       # site -> kinds of failure
        self.dates: dict[str, dict] = {}
        self.touched: set[str] = set()
        self.touched_boards: set[tuple] = set()
        self.boards_read = 0
        self.texts: dict[str, tuple[str, str]] = {}                    # posting -> what Tavily sent with the result
        with database.get_connection() as connection:
            store.initialize(connection)
            self.rows, self.boards = store.load_rows(connection), store.saved_boards(connection)
            self.saved_dates = store.search_dates(connection)
            known, _ = store.known_links(connection)
        for board in known.values():
            self.add_board(board)
        self.by_board = defaultdict(set)
        for key, row in self.rows.items():
            self.by_board[row["site"], row["tenant"].casefold()].add(key)
        self.judge(self.rows)

    def add_board(self, board: Board) -> None:
        if board.tenant and sites.SITES[board.site].list and board.key not in self.boards:
            self.boards[board.key] = store.SavedBoard(board)
            self.touched_boards.add(board.key)

    def judge(self, keys) -> None:
        self.touched |= {row["posting_key"] for row in store.judge([self.rows[key] for key in keys], self.settings)}

    def save(self) -> None:
        with database.get_connection() as connection:
            store.save_rows(connection, [self.rows[key] for key in self.touched])
            for key in self.touched_boards:
                store.save_board(connection, self.boards[key])
        self.touched, self.touched_boards = set(), set()

    def failed(self, site, error) -> None:
        self.problems[site][error.kind if isinstance(error, Unreadable) else FAILED] += 1

    # Company boards.
    def read_boards(self) -> None:
        waiting = _in_turn([saved for saved in self.boards.values() if saved.read_on != self.today],
                           lambda saved: saved.board.site)
        if waiting:
            self.tell(f"Reading {len(waiting)} company job boards")
        for index, saved in enumerate(waiting, 1):
            if self.reader.stopped(saved.board.site):
                self.problems[saved.board.site][PAUSED if self.reader.guard.stopped else BLOCKED] += 1
                continue
            self.read_board(saved)
            if index % SAVE_EVERY == 0:
                self.save()
                self.tell(f"Read {index} of {len(waiting)} company job boards")
        self.save()

    def read_board(self, saved) -> None:
        board = saved.board
        try:
            listings, complete = sites.read_list(self.reader, board, self.roles)
        except Exception as error:                      # one site never stops the others
            self.failed(board.site, error)
            if isinstance(error, Unreadable) and error.kind == MISSING:
                saved.read_on = self.today              # the board is gone; its saved jobs stay as they are
                self.touched_boards.add(board.key)
            return
        self.boards_read += 1
        keys = set()
        for listing in listings:
            if not listing.posting_id:
                continue
            store.add_listed(self.rows, listing, self.settings, self.candidate, self.now)
            keys.add(listing.key)
        if company := next((listing.company for listing in listings if listing.company), ""):
            saved.board = Board(board.site, board.tenant, company)
        if complete:
            for key in self.by_board[board.key] - keys:
                if not self.rows[key]["closed"]:
                    self.rows[key]["closed"] = True
                    self.touched.add(key)
                    self.judge([key])
        self.by_board[board.key] |= keys
        self.seen[board.site] |= keys
        self.touched |= keys
        self.judge(keys)
        saved.read_on, saved.complete = self.today, complete
        self.touched_boards.add(board.key)

    # Web searches.
    def search(self, providers: Providers, searches) -> list[str]:
        left = 0
        for search in searches:
            row = self.dates.setdefault(search.site.key, dict(start=search.start, failed=False, searched=False))
            row["start"] = min(row["start"], search.start)
            if providers.none_left:
                row["failed"], left = True, left + 1
                continue
            self.tell(f"Searching {search.site.name}: {', '.join(search.roles)}")
            from src import run_journal         # readable run logs (J-07), reporting only
            try:
                found = providers.run(search)
                row["searched"] = True
                run_journal.step_note(f"Searched {search.site.name} for {', '.join(search.roles)} (posted since "
                                      f"{search.start}): {len(found)} posting(s) found.", step="10-job-board-search")
                with database.get_connection() as connection:
                    self.add_found(found)
                    store.save_search_date(connection, search.site.key, search.roles, self.today)
            except SearchFailed as error:
                self.add_found(error.found)
                row["failed"], left = True, left + 1
                run_journal.error(error, step="10-job-board-search", job={},
                                  what=f"searching {search.site.name}; it is made again in a later run")
        self.save()
        if not left:
            return []
        if providers.credits_gone:
            return [CREDITS_GONE]
        if providers.none_left and set(providers.out.values()) == {"auth_configuration"}:
            return [NO_KEYS]
        return [SEARCH_DOWN] if providers.none_left else [f"{left} searches failed and will be made again in a later run."]

    def add_found(self, listings) -> None:
        for listing in listings:
            self.add_board(listing.board)
            if listing.posting_id:
                self.seen[listing.site].add(listing.key)
                if listing.key not in self.rows:
                    self.rows[listing.key] = store.new_row(listing, self.now)
                    self.by_board[listing.board.key].add(listing.key)
                    self.touched.add(listing.key)
                    board = self.boards.get(listing.board.key)
                    if board and board.read_on == self.today and board.complete:
                        self.rows[listing.key]["closed"] = True         # today's full list does not have it
                        self.judge([listing.key])

    # Postings.
    def fill_company(self, row) -> None:
        """One posting's page has named this board's company; its other postings are the same company's."""
        board = self.boards.get((row["site"], row["tenant"].casefold()))
        if board and board.board.company and row["description"] and not row["company"]:
            row["company"] = board.board.company
            self.touched.add(row["posting_key"])

    def read_postings(self) -> None:
        waiting = _in_turn([row for row in self.rows.values() if store.to_read(row)], lambda row: row["site"])
        if waiting:
            self.tell(f"Reading up to {len(waiting)} job pages")
        for index, row in enumerate(waiting, 1):
            self.fill_company(row)
            if store.complete(row) or self.reader.stopped(row["site"]) or self.use_page_text(row):
                continue
            self.read_posting(row)
            if index % SAVE_EVERY == 0:
                self.save()
                self.tell(f"Read {index} of {len(waiting)} job pages")
        self.save()

    def use_page_text(self, row) -> bool:
        """Whether Tavily's text of this page passes every check, so that the page need not be opened."""
        if row["posting_key"] not in self.texts or host_of(row["url"]) in self.reader.refused[row["site"]]:
            return False
        # Some lists name no company; then the text must name the one that another posting of this board states.
        company = row["company"] or row["tenant"] and next(
            (self.rows[key]["company"] for key in sorted(self.by_board[row["site"], row["tenant"].casefold()])
             if self.rows[key]["company"]), "")
        listing = page_text.read(row, company, *self.texts[row["posting_key"]])
        if listing is None:
            return False
        store.add_page_text(row, listing, self.settings, self.candidate)
        self.touched.add(row["posting_key"])
        self.judge([row["posting_key"]])
        return True

    def read_posting(self, row) -> None:
        from src.ats_search.boards import Listing
        known = Listing(row["site"], row["tenant"], row["posting_id"], row["url"], row["title"], row["company"],
                        row["location"], row["description"] or "", row["posted"])
        try:
            listing = sites.read(self.reader, known)
        except Exception as error:
            kind = error.kind if isinstance(error, Unreadable) else FAILED
            from src import run_journal         # readable run logs (J-07), reporting only
            if kind == MISSING:
                row["closed"] = True
                run_journal.note(f"Posting gone (closed): {row.get('title') or ''} at {row.get('company') or ''}, "
                                 f"{run_journal.safe_link(row.get('url'))}.", step="10-job-board-search", job={})
            else:
                row["reads"] += kind == FAILED
                self.failed(row["site"], error)
                run_journal.error(error, step="10-job-board-search", job={},
                                  what=f"reading the posting {run_journal.safe_link(row.get('url'))}")
        else:
            store.add_read(row, listing, self.settings, self.candidate)
            board = self.boards.get((row["site"], row["tenant"].casefold()))
            if board and known.description and listing.company and not board.board.company:
                board.board = Board(board.board.site, board.board.tenant, listing.company)
                self.touched_boards.add(board.board.key)
        self.touched.add(row["posting_key"])
        self.judge([row["posting_key"]])

    # The report.
    def report(self, saved, credits, notes) -> Report:
        report = Report(notes=notes, credits=credits, boards_read=self.boards_read, jobs_changed=saved.changed)
        for key, site in sites.SITES.items():
            rows = [self.rows[posting] for posting in self.seen[key]]
            removed = Counter(row["reason_kind"] for row in rows if not row["kept"])
            outcomes = Counter(saved.outcomes.get(row["posting_key"]) for row in rows)
            dates = self.dates.get(key)
            report.sites[key] = dict(
                searched=("" if dates is None else f"{dates['start']} to {self.today}" if dates["searched"] else "Not searched"),
                search_failed=bool(dates and dates["failed"]), found=len(rows),
                removed={name: removed[name] for name in filters.KINDS if removed[name]},
                waiting=sum(store.to_read(row) for row in rows),
                already=outcomes[store.ALREADY], updated=outcomes[store.UPDATED], new=outcomes[store.NEW],
                problems=dict(self.problems[key]))
            for kind, count in self.problems[key].items():
                if kind in (BLOCKED, PAUSED):
                    report.notes.append(f"{site.name} was left alone for now: {WHY[kind]}.")
        return report


def run(*, resume_hash=None, again=False, enabled=None, guard=None, tell=lambda text: None) -> Report:
    """``again``: the button, which works with the checkbox off and repeats today's searches."""
    settings = saved_settings.load()
    if not again and not (settings.enabled if enabled is None else enabled):
        return Report("off", [OFF])
    roles = settings.list("roles")
    if not roles:
        return Report("no_roles", [NO_ROLES])
    from src.candidate_location import candidate_for_resume
    today = _today()
    before = {name: search_credits.used(name, search_credits.BOARDS) for name in NAMES}
    with create_http_client() as client:
        guard = guard or RateLimitGuard()
        guard.install(client)
        step = _Run(settings, Reader(client, guard), candidate_for_resume(resume_hash), today, tell)
        step.read_boards()
        providers = Providers(client)
        notes = step.search(providers, due(roles, step.saved_dates, today, saved_settings.first_search_days(), again=again))
        notes += [] if providers.page_text else [PAGE_TEXT_OFF]
        step.texts = providers.texts
        step.read_boards()                              # the companies the searches just found
        step.read_postings()
    tell("Comparing with the saved jobs")
    saved = store.save_jobs(step.rows.values())
    credits = {name: max(search_credits.used(name, search_credits.BOARDS) - before[name], 0) for name in NAMES}
    report = step.report(saved, credits, notes)
    saved_settings.save(filtered_with=settings.filter_key)
    refresh_after_saving(saved)
    return report


def refilter_if_needed() -> bool:
    """After a box changed, filter the saved postings again. Returns whether the page must load again.

    The caller holds the run lock: a run in progress filters with the boxes it started with."""
    settings = saved_settings.load()
    if not settings.filter_again:
        return False
    saved = store.refilter(settings)
    saved_settings.save(filtered_with=settings.filter_key)
    refresh_after_saving(saved)
    return True


def keep(posting_key: str) -> None:
    refresh_after_saving(store.keep(posting_key))


def refresh_after_saving(saved) -> None:
    """Group the changed jobs with their copies and rate them against the saved searches, only those."""
    from src import job_groups
    from src.score_jobs import refresh_matches_of
    if saved.changed:
        job_groups.refresh()
        refresh_matches_of(saved.records)
