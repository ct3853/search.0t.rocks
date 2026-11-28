#!/usr/bin/env python3
"""Convert common data-dump formats to JSONL -- or stream straight into Solr.

Formats: .jsonl (validate/normalize) .json (array, single doc, or a Solr
export's response.docs) .csv .tsv (other delimiters via --delimiter)
.xml (Solr <add><doc><field name=..> format or generic repeated-record XML)
.xlsx (first sheet; stdlib zipfile reader). Any text format may be gzipped
(.gz). Unknown extensions are sniffed (PK zip -> xlsx, '<' -> xml,
'[' -> json array, '{' -> jsonl, else csv-sniff).

Usage:
  convert-to-jsonl.py DATA.csv                        # writes DATA.jsonl
  convert-to-jsonl.py DATA.xlsx -o out.jsonl
  convert-to-jsonl.py DATA.csv --url http://HOST:8983/solr/COLL/update
      [--batch 5000] [--commit-within MS] [--id-field email]

Options:
  --id-field NAME   Copy this column into Solr's uniqueKey "id"
                    (e.g. an email/username column). Rows lacking it fall
                    back to a stable uuid5 of their content, so re-running
                    the same file overwrites instead of duplicating.
  --no-auto-id      Never generate ids (Solr will assign random UUIDs;
                    re-running an import WILL duplicate docs).
  --delimiter C     Force CSV delimiter (use "\\t" for tab).

Notes/limitations:
  - CSV/TSV/XLSX values stay strings; Solr coerces them for numeric fields.
  - .xlsx dates come out as raw serial numbers (styles are not parsed).
  - Huge single-file JSON arrays are loaded whole; convert them to JSONL
    first if memory is tight (everything else streams).
  - Field names pass through unchanged apart from whitespace stripping --
    schema mapping is up to you (fields not in the schema are dropped by
    Solr when autoCreateFields=false).

Always verify imports afterwards:
  curl 'http://HOST:8983/solr/COLL/select?q=*:*&rows=0'  (compare numFound)
"""
import argparse
import csv
import gzip
import io
import json
import os
import re
import sys
import time
import urllib.request
import uuid
import zipfile
import xml.etree.ElementTree as ET

csv.field_size_limit(64 * 1024 * 1024)


# ---------------------------------------------------------------- sources

def iter_jsonl(f, stats):
    for line in f:
        s = line.strip()
        if not s:
            continue
        try:
            doc = json.loads(s)
        except json.JSONDecodeError:
            stats["bad"] += 1
            continue
        if isinstance(doc, dict):
            yield doc
        else:
            stats["bad"] += 1


def iter_json_file(path, stats):
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError:
            stats["bad"] += 1
            return
    if isinstance(data, dict):
        # A Solr select-export?
        resp = data.get("response")
        if isinstance(resp, dict) and isinstance(resp.get("docs"), list):
            data = resp["docs"]
        else:
            data = [data]
    for doc in data if isinstance(data, list) else []:
        if isinstance(doc, dict):
            yield doc
        else:
            stats["bad"] += 1


def iter_csv(path, args, stats):
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt", encoding="utf-8-sig", errors="replace", newline="") as f:
        if args.delimiter:
            delim = args.delimiter.encode().decode("unicode_escape")
        elif path.lower().endswith((".tsv", ".tsv.gz")):
            delim = "\t"
        else:
            sample = f.read(65536)
            f.seek(0)
            try:
                delim = csv.Sniffer().sniff(sample, delimiters=",\t;|").delimiter
            except csv.Error:
                delim = ","
        reader = csv.reader(f, delimiter=delim)
        try:
            header = next(reader)
        except StopIteration:
            return
        names = [h.strip() for h in header]
        for row in reader:
            if not any(cell.strip() for cell in row):
                continue
            doc = {}
            for i, name in enumerate(names):
                if not name:
                    continue
                doc[name] = row[i].strip() if i < len(row) else ""
            if doc:
                yield doc


def iter_xml(path, stats):
    """Depth-2 elements are docs; their depth-3 children are fields.

    Solr export style (<field name="k">v</field>) uses the name attribute;
    anything else uses the tag name. Repeated names become lists.
    """
    depth = 0
    cur = None
    for event, elem in ET.iterparse(path, events=("start", "end")):
        tag = elem.tag.rsplit("}", 1)[-1]
        if event == "start":
            depth += 1
            if depth == 2:
                cur = {}
        else:
            if depth == 3 and cur is not None:
                name = elem.get("name") if tag == "field" and elem.get("name") else tag
                val = (elem.text or "").strip()
                if name in cur:
                    if not isinstance(cur[name], list):
                        cur[name] = [cur[name]]
                    cur[name].append(val)
                else:
                    cur[name] = val
                elem.clear()
            elif depth == 2 and cur is not None:
                if not cur and elem.attrib:
                    cur = {k: v.strip() for k, v in elem.attrib.items()}
                if cur:
                    yield cur
                else:
                    stats["bad"] += 1
                cur = None
                elem.clear()
            depth -= 1


def _col_index(ref: str) -> int:
    letters = re.match(r"[A-Z]+", ref.upper())
    n = 0
    for ch in ref:
        if ch.isalpha():
            n = n * 26 + (ord(ch.upper()) - 64)
        else:
            break
    return n - 1


def iter_xlsx(path, stats):
    z = zipfile.ZipFile(path)

    def local(tag):
        return tag.rsplit("}", 1)[-1]

    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for _, el in ET.iterparse(z.open("xl/sharedStrings.xml"), events=("end",)):
            if local(el.tag) == "si":
                shared.append("".join(
                    t.text or "" for t in el.iter() if local(t.tag) == "t"))
                el.clear()

    sheets = sorted(n for n in z.namelist()
                    if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))
    if not sheets:
        sys.exit("xlsx: no worksheet found")

    def rows():
        for _, el in ET.iterparse(z.open(sheets[0]), events=("end",)):
            if local(el.tag) != "row":
                continue
            cells = {}
            for c in el:
                if local(c.tag) != "c":
                    continue
                idx = _col_index(c.get("r", "A1"))
                t = c.get("t", "")
                v = None
                if t == "inlineStr":
                    v = "".join(x.text or "" for x in c.iter()
                                if local(x.tag) == "t")
                else:
                    for x in c:
                        if local(x.tag) == "v":
                            v = x.text
                            break
                    if v is not None and t == "s":
                        v = shared[int(v)] if v.isdigit() and int(v) < len(shared) else ""
                    elif v is not None and t == "b":
                        v = "true" if v == "1" else "false"
                cells[idx] = (v or "").strip()
            el.clear()
            yield cells

    it = rows()
    try:
        header_cells = next(it)
    except StopIteration:
        return
    names = {i: h.strip() for i, h in header_cells.items() if h.strip()}
    for cells in it:
        doc = {names[i]: v for i, v in cells.items() if i in names and v != ""}
        if doc:
            yield doc


def sniff_and_iter(path, args, stats):
    ext = os.path.basename(path).lower()
    for suf in (".gz",):
        if ext.endswith(suf):
            ext = ext[: -len(suf)]
    if ext.endswith(".jsonl"):
        op = gzip.open if path.endswith(".gz") else open
        with op(path, "rt", encoding="utf-8-sig", errors="replace") as f:
            yield from iter_jsonl(f, stats)
    elif ext.endswith(".json"):
        yield from iter_json_file(path, stats)
    elif ext.endswith((".csv", ".tsv", ".txt", ".tab")):
        yield from iter_csv(path, args, stats)
    elif ext.endswith(".xml"):
        yield from iter_xml(path, stats)
    elif ext.endswith(".xlsx"):
        yield from iter_xlsx(path, stats)
    else:
        with open(path, "rb") as f:
            magic = f.read(4)
        if magic[:2] == b"PK":
            yield from iter_xlsx(path, stats)
            return
        head = magic.lstrip().decode("latin-1", "replace")[:1]
        if head == "<":
            yield from iter_xml(path, stats)
        elif head == "[":
            yield from iter_json_file(path, stats)
        elif head == "{":
            with open(path, encoding="utf-8-sig", errors="replace") as f:
                yield from iter_jsonl(f, stats)
        else:
            yield from iter_csv(path, args, stats)


# ---------------------------------------------------------------- solr sink

def post(url: str, payload: bytes) -> dict:
    req = urllib.request.Request(
        url, data=payload,
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=300) as r:
        body = json.load(r)
    if body.get("responseHeader", {}).get("status") != 0:
        raise RuntimeError(json.dumps(body)[:500])
    return body


# ---------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Convert data dumps (csv/tsv/json/jsonl/xml/xlsx[/gz]) "
                    "to JSONL, or stream them straight into Solr with --url.")
    ap.add_argument("input", help="input file")
    ap.add_argument("-o", "--out", help="output .jsonl path "
                                        "(default: <input>.jsonl)")
    ap.add_argument("--url", help="Solr update URL; import instead of writing "
                                  "(e.g. http://localhost:8983/solr/BigData/update)")
    ap.add_argument("--batch", type=int, default=5000, help="docs per POST")
    ap.add_argument("--commit-within", type=int, default=0, metavar="MS",
                    help="rely on commitWithin instead of a final hard commit")
    ap.add_argument("--id-field", help="copy this column into Solr's 'id'")
    ap.add_argument("--no-auto-id", action="store_true",
                    help="never generate ids (re-runs will duplicate)")
    ap.add_argument("--delimiter", help="force CSV delimiter ('\\t' for tab)")
    args = ap.parse_args()

    stats = {"bad": 0}
    good = skipped = batches = 0
    t0 = time.time()
    batch: list[str] = []

    url = args.url
    if url and args.commit_within:
        url += ("&" if "?" in url else "?") + f"commitWithin={args.commit_within}"

    out_path = args.out
    if not url:
        if not out_path:
            base = args.input[:-3] if args.input.endswith(".gz") else args.input
            out_path = os.path.splitext(base)[0] + ".jsonl"
        out = open(out_path, "w", encoding="utf-8")
    else:
        out = None

    def flush():
        nonlocal batch, batches, skipped
        if not batch:
            return
        payload = ("[" + ",".join(batch) + "]").encode("utf-8")
        try:
            post(url, payload)
        except Exception as e:
            print(f"\nbatch failed ({e}); retrying doc-by-doc", file=sys.stderr)
            for doc in batch:
                try:
                    post(url, ("[" + doc + "]").encode("utf-8"))
                except Exception as de:
                    skipped += 1
                    if skipped <= 5:
                        print(f"skipped doc: {de}", file=sys.stderr)
        batches += 1
        batch = []

    try:
        for doc in sniff_and_iter(args.input, args, stats):
            if not args.no_auto_id and "id" not in doc:
                if args.id_field and doc.get(args.id_field):
                    doc["id"] = str(doc[args.id_field])
                else:
                    doc["id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(
                        doc, sort_keys=True, ensure_ascii=False, default=str)))
            line = json.dumps(doc, ensure_ascii=False)
            good += 1
            if out is not None:
                out.write(line + "\n")
                if good % 100000 == 0:
                    print(f"\r{good} rows...", end="", flush=True)
            else:
                batch.append(line)
                if len(batch) >= args.batch:
                    flush()
                    print(f"\r{good} docs sent in {batches} batches "
                          f"({stats['bad']} bad rows)...", end="", flush=True)
    finally:
        if out is not None:
            out.close()
    if url:
        flush()
        if not args.commit_within:
            post(url + ("&" if "?" in url else "?") + "commit=true", b"[]")

    dt = time.time() - t0
    rate = good / dt if dt > 0 else 0
    if url:
        print(f"\ndone: sent={good - skipped} skipped={skipped} "
              f"bad_rows={stats['bad']} batches={batches} "
              f"in {dt:.1f}s ({rate:.0f} docs/s)")
        print("verify: curl -s '<select-url>?q=*:*&rows=0' | check numFound")
    else:
        print(f"done: wrote {good} docs to {out_path} "
              f"({stats['bad']} bad rows skipped) in {dt:.1f}s")
        print("import: import-jsonl.py " + out_path + " --url "
              "http://HOST:8983/solr/COLL/update")


if __name__ == "__main__":
    main()
