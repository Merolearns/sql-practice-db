"""sql-practice-db web UI: the 40 practice queries in the browser.

Thin layer over the files already in this repo — check.py, seed.py and
queries/*.sql are untouched. The home page reads live stats from
company.db, /query/<nn> runs the repo's own query file, and /practice
lets you write your own SELECT against a read-only connection.

If company.db is missing it is built automatically on startup
(schema.sql + seed.py, the same steps build.sh runs).
"""

import re
import sqlite3
from pathlib import Path

from flask import Flask, abort, render_template, request

# check.py holds the sample-answer parsing; reuse it, don't re-implement it
from check import EXPECTED, load_expected, resolve

app = Flask(__name__)


@app.template_filter("fmt")
def _fmt(value):
    """Whole-number floats (like 103180.0 from ROUND(AVG())) print
    without the trailing .0; everything else prints as-is."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)

HERE = Path(__file__).parent
DB = HERE / "company.db"
QUERIES = HERE / "queries"
SCHEMA = HERE / "schema.sql"
MAX_ROWS = 200

TABLES = ["departments", "employees", "projects",
          "employee_projects", "sales"]

# topic groups for the home-page index (same order as the README)
TOPIC_GROUPS = [
    ("The basics", range(1, 7)),
    ("Aggregates", range(7, 8)),
    ("Joins", range(8, 10)),
    ("GROUP BY and HAVING", range(10, 12)),
    ("Multi-table joins", range(12, 15)),
    ("Subqueries", range(15, 20)),
    ("CTEs", range(20, 22)),
    ("CASE expressions", range(22, 24)),
    ("Dates", range(24, 26)),
    ("Self-joins and UNION", range(26, 29)),
    ("Window functions", range(29, 35)),
    ("The tricky ones", range(35, 38)),
    ("Final boss", range(38, 41)),
]


def ensure_db():
    """Build company.db if it isn't there yet (schema.sql, then seed.py)."""
    if DB.exists():
        return
    con = sqlite3.connect(DB)
    con.executescript(SCHEMA.read_text(encoding="utf-8"))
    con.commit()
    con.close()
    import seed  # seed.py seeds the database its module is next to
    seed.main()


def _connect(read_only=False):
    if read_only:
        return sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    return sqlite3.connect(DB)


def _skip_ws_comments(text, i):
    """Advance past whitespace, a BOM, -- line comments and /* */ comments."""
    n = len(text)
    while i < n:
        if text[i].isspace() or text[i] == "\ufeff":
            i += 1
        elif text.startswith("--", i):
            j = text.find("\n", i)
            i = n if j == -1 else j + 1
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j == -1 else j + 2
        else:
            break
    return i


def _read_word(text, i):
    """(word, next index) at i, or ("", i) if no word starts there."""
    m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", text[i:])
    return (m.group(0), i + len(m.group(0))) if m else ("", i)


def _skip_parens(text, i):
    """Skip one balanced (...) group, ignoring parens inside strings,
    quoted identifiers, and comments.

    A "(" or ")" inside "a(b", `a)b`, [a(b], a -- comment, or a /* */
    comment is not a real paren — counting it ends the group early and
    the practice guard then rejects a plain WITH ... SELECT.
    """
    n = len(text)
    depth = 0
    while i < n:
        ch = text[i]
        if ch == "'":
            i += 1
            while i < n:
                if text[i] == "'":
                    if text[i + 1:i + 2] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch in "\"`[":
            # quoted identifier, same escapes as _skip_identifier
            closer = {"\"": "\"", "`": "`", "[": "]"}[ch]
            i += 1
            while i < n:
                if text[i] == closer:
                    if closer == "\"" and text[i + 1:i + 2] == "\"":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if text.startswith("--", i):
            j = text.find("\n", i)
            i = n if j == -1 else j + 1
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j == -1 else j + 2
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            i += 1
            if depth == 0:
                return i
            continue
        i += 1
    return i


def _skip_identifier(text, i):
    """Skip one identifier at i: a bare word, or a quoted one.

    SQLite lets a CTE be named "one", `one` or [one] as well as one --
    _read_word matches none of the quoted forms, so WITH "one" AS ...
    used to come back with no keyword at all and the practice page
    rejected a plain SELECT with a misleading "Only SELECT" error.
    An unterminated quote returns i unchanged, so the statement is
    rejected, never allowed.
    """
    if i < len(text) and text[i] in "\"`[":
        closer = {"\"": "\"", "`": "`", "[": "]"}[text[i]]
        j = i + 1
        n = len(text)
        while j < n:
            if text[j] == closer:
                if closer == "\"" and text[j + 1:j + 2] == "\"":
                    j += 2  # "" inside a "..." name is an escaped quote
                    continue
                return j + 1
            j += 1
        return i
    _, i = _read_word(text, i)
    return i


def _statement_keyword(sql):
    """Keyword of the statement that will actually run.

    Skips leading whitespace and -- and /* */ comments. For WITH,
    skips the CTE definitions and returns the keyword of the statement
    after them, so WITH ... DELETE is caught here instead of failing
    on the read-only connection with a raw sqlite error. For EXPLAIN,
    returns the keyword of the explained statement, so EXPLAIN SELECT
    is allowed but EXPLAIN DELETE is still caught. A statement
    it can't parse returns "" (or the wrong word) and is rejected,
    never allowed.
    """
    i = _skip_ws_comments(sql, 0)
    word, i = _read_word(sql, i)
    if word.upper() == "EXPLAIN":
        # EXPLAIN [QUERY PLAN] <statement> — look at the statement
        i = _skip_ws_comments(sql, i)
        word, i = _read_word(sql, i)
        if word.upper() == "QUERY":
            i = _skip_ws_comments(sql, i)
            word, i = _read_word(sql, i)  # PLAN
            i = _skip_ws_comments(sql, i)
            word, i = _read_word(sql, i)
    if word.upper() != "WITH":
        return word.upper()
    # WITH [RECURSIVE] name [(cols)] AS [NOT] MATERIALIZED (select) [, ...]
    i = _skip_ws_comments(sql, i)
    word, i = _read_word(sql, i)
    if word.upper() == "RECURSIVE":
        i = _skip_ws_comments(sql, i)
    while True:
        i = _skip_identifier(sql, i)  # CTE name, bare or quoted
        i = _skip_ws_comments(sql, i)
        if i < len(sql) and sql[i] == "(":  # optional column list
            i = _skip_parens(sql, i)
            i = _skip_ws_comments(sql, i)
        _, i = _read_word(sql, i)  # AS
        i = _skip_ws_comments(sql, i)
        word, i = _read_word(sql, i)
        if word.upper() == "NOT":
            i = _skip_ws_comments(sql, i)
            _, i = _read_word(sql, i)  # MATERIALIZED
            i = _skip_ws_comments(sql, i)
        elif word.upper() == "MATERIALIZED":
            i = _skip_ws_comments(sql, i)
        if i < len(sql) and sql[i] == "(":  # the CTE body
            i = _skip_parens(sql, i)
        i = _skip_ws_comments(sql, i)
        if i < len(sql) and sql[i] == ",":
            i = _skip_ws_comments(sql, i + 1)
            continue
        break
    word, _ = _read_word(sql, i)
    return word.upper()


def _run_error(exc):
    # a write attempt on the read-only connection gets the same plain
    # wording as check.py instead of sqlite's "readonly database"
    if "readonly" in str(exc).lower():
        return ("That query tried to change the database — only SELECT "
                "queries can be run or checked here.")
    return f"The query failed to run: {exc}"


def _run(sql, read_only=False):
    """Run one SELECT and return (columns, rows, truncated).

    Rows are capped at MAX_ROWS; one extra row is fetched so a result
    of exactly MAX_ROWS isn't reported as capped when nothing was cut.
    """
    con = _connect(read_only=read_only)
    try:
        cur = con.execute(sql)
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = cur.fetchmany(MAX_ROWS + 1)
        return cols, rows[:MAX_ROWS], len(rows) > MAX_ROWS
    finally:
        con.close()


def _load_queries():
    """One dict per query file: number, name, question, sql, covered?"""
    items = []
    for path in sorted(QUERIES.glob("*.sql")):
        num = int(path.stem.split("_", 1)[0])
        text = path.read_text(encoding="utf-8")
        first = text.splitlines()[0] if text else ""
        question = first.lstrip("- ").strip()
        items.append({
            "num": num,
            "num_str": f"{num:02d}",
            "name": path.stem[3:],
            "question": question,
            "sql": text.strip(),
            "covered": (EXPECTED / f"{path.stem}.txt").exists(),
        })
    return items


QUERIES_INDEX = _load_queries()
BY_NUM = {q["num"]: q for q in QUERIES_INDEX}


def _stats():
    con = _connect()
    try:
        row = con.execute(
            "SELECT COUNT(*), ROUND(AVG(salary)), MIN(salary), MAX(salary)"
            " FROM employees").fetchone()
        return {
            "headcount": row[0],
            "avg_salary": int(row[1]),  # ROUND(AVG()) comes back a float
            "lowest_salary": row[2],
            "highest_salary": row[3],
            "departments": con.execute(
                "SELECT COUNT(*) FROM departments").fetchone()[0],
            "projects": con.execute(
                "SELECT COUNT(*) FROM projects").fetchone()[0],
            "sales": con.execute(
                "SELECT COUNT(*) FROM sales").fetchone()[0],
            "total_sales": con.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM sales").fetchone()[0],
        }
    finally:
        con.close()


def _schema_summary():
    con = _connect()
    try:
        out = []
        for table in TABLES:
            cols = [r[1] for r in con.execute(
                f"PRAGMA table_info({table})").fetchall()]
            count = con.execute(
                f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            out.append({"name": table, "columns": cols, "rows": count})
        return out
    finally:
        con.close()


def _check_answer(num):
    """Run the repo query and compare with expected/ — same inputs as
    check.py, reported as (ok, problems, want_cols, want_rows)."""
    query_path, expected_path = resolve(f"{num:02d}")
    want_cols, want_rows = load_expected(expected_path)
    # read-only, like the practice route: the file is learner-edited,
    # and on a read-write connection a DROP in it would run for real
    cols, rows, _ = _run(query_path.read_text(encoding="utf-8"), read_only=True)
    got_rows = [[str(v) for v in row] for row in rows[:len(want_rows)]]
    problems = []
    if cols != want_cols:
        problems.append(f"columns: expected {want_cols}, got {cols}")
    for i, (want, got) in enumerate(zip(want_rows, got_rows)):
        if want != got:
            problems.append(f"row {i + 1}: expected {want}, got {got}")
            break
    if len(got_rows) < len(want_rows):
        problems.append(
            f"only {len(got_rows)} rows, sample answer has {len(want_rows)}")
    return not problems, problems, want_cols, want_rows


@app.route("/", methods=["GET"])
def index():
    groups = []
    for label, nums in TOPIC_GROUPS:
        members = [q for q in QUERIES_INDEX if q["num"] in nums]
        if members:
            groups.append({"label": label, "queries": members})
    return render_template(
        "index.html",
        stats=_stats(),
        schema=_schema_summary(),
        groups=groups,
    )


@app.route("/query/<int:num>", methods=["GET", "POST"])
def query_page(num):
    q = BY_NUM.get(num)
    if q is None:
        abort(404)
    cols = rows = None
    truncated = False
    check = None  # (ok, problems) once "Check my answer" is pressed
    error = None
    if request.method == "POST":
        if request.form.get("action") == "check" and q["covered"]:
            try:
                ok, problems, _, _ = _check_answer(num)
                check = (ok, problems)
            except sqlite3.Error as exc:
                error = _run_error(exc)
        else:
            try:
                cols, rows, truncated = _run(q["sql"], read_only=True)
            except sqlite3.Error as exc:
                error = _run_error(exc)
    return render_template(
        "query.html", q=q, cols=cols, rows=rows, truncated=truncated,
        check=check, error=error, max_rows=MAX_ROWS,
        prev_q=BY_NUM.get(num - 1), next_q=BY_NUM.get(num + 1),
    )


@app.route("/practice", methods=["GET", "POST"])
def practice():
    sql = request.form.get("sql", "").strip() if request.method == "POST" else ""
    if request.method == "GET" and not sql:
        sql = "SELECT name, salary FROM employees\nORDER BY salary DESC\nLIMIT 10;"
    cols = rows = None
    truncated = False
    error = None
    if request.method == "POST":
        # only SELECT statements, against a read-only connection.
        # _statement_keyword looks past leading comments and any
        # WITH ... CTE definitions, so the word it returns is the
        # statement that will actually run.
        if not sql:
            error = "Type a query first — the box is empty."
        elif _statement_keyword(sql) not in ("SELECT", "VALUES"):
            error = ("Only SELECT (and WITH ... SELECT) statements are "
                     "allowed here — no INSERT, UPDATE, DELETE, DROP, "
                     "or anything that changes the database. VALUES and "
                     "EXPLAIN of a SELECT work too.")
        else:
            try:
                cols, rows, truncated = _run(sql, read_only=True)
            except sqlite3.Error as exc:
                if "only execute one statement" in str(exc):
                    # pasting two queries at once is the usual cause;
                    # sqlite's wording ("You can only execute one
                    # statement at a time") means nothing to a learner
                    error = ("Run one statement at a time — this box "
                             "takes a single query. Remove everything "
                             "after the first semicolon and run it again.")
                else:
                    error = f"That didn't run: {exc}"
    return render_template(
        "practice.html", sql=sql, cols=cols, rows=rows,
        truncated=truncated, error=error, max_rows=MAX_ROWS,
    )


@app.route("/schema", methods=["GET"])
def schema_page():
    table = request.args.get("table", "employees")
    if table not in TABLES:
        abort(404)
    con = _connect()
    try:
        cols = [r[1] for r in con.execute(
            f"PRAGMA table_info({table})").fetchall()]
        rows = con.execute(
            f"SELECT * FROM {table} LIMIT 20").fetchall()
        count = con.execute(
            f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        con.close()
    return render_template(
        "schema.html", tables=TABLES, table=table,
        cols=cols, rows=rows, count=count,
    )


@app.errorhandler(404)
def not_found(error):
    return render_template("404.html"), 404


ensure_db()

if __name__ == "__main__":
    app.run(debug=True)
