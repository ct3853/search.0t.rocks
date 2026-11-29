# Zero Trust Search Engine

This repository contains all the code nessecary to create your own version of https://search.0t.rocks.


### Quickstart
To get your search engine running quickly on a single Linux host:
 1. Install Docker with Docker Compose
 2. Run `docker compose build; docker compose up`
 3. Run `bash run.sh`
 4. Visit `http://your-ip:3000`

### Converting Data
This is the hard part and completely up to you. You need to convert data into a standard format before it can be imported. See `sample.jsonl` for the example data.

### Importing Data
The old SimplePostTool (`bin/post`) is gone in Solr 10, and on every supported version it routes `.jsonl` files to the Tika `/update/extract` handler, which is not loaded by default (Solr 9) or removed entirely (Solr 10). `/update` also rejects the `application/jsonl` content type directly. The version-independent recipe is to stream the file in batches of JSON arrays with `convert-and-import-jsonl.py`:

  `convert-and-import-jsonl.py DATA.csv
  convert-and-import-jsonl.py DATA.xlsx -o out.jsonl
  convert-and-import-jsonl.py DATA.csv --url http://HOST:8983/solr/COLL/update
      [--batch 5000] [--commit-within MS] [--id-field email]`


It validates each line, posts in batches of 5,000, retries a failed batch document-by-document so one bad record can't sink the rest, and hard-commits at the end. Works unchanged against Solr 9 and 10. Documents carrying an `id` field overwrite in place, so re-running an import does not create duplicates.

Always verify an import afterwards:
  `curl 'http://<your host>:8983/solr/BigData/select?q=*:*&rows=0'` and compare `numFound` to your source line count.

Note: schemaless mode is disabled on BigData (see run.sh), so fields not defined in the schema are silently dropped on import.

### Making Changes
If you make changes to code in the "dataapp" directory, you can re-build your app by re-running step 1 of Quickstart.

---

#### Considerations / Warnings
- Solr is very complex. If you intend on extending on the existing schema or indexing large quantities (billions) of documents, you will want to learn more about how it works.
- Keep backups, things will go wrong if you deviate the standard path.
- Don't be evil.
