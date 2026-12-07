# Ledger job

The nightly job that turns the bank's transaction files into the finance team's daily totals.
The bank drops `tx-*.csv` files into an input folder; the job reads them (in name order), checks
every row, and writes three files to an output folder:

- `daily.csv`: `account,date,total,count`, one row per account and day, totals in EUR to the cent;
- `rejects.csv`: `file,line,txn_id,reason` for every row that could not be used;
- `summary.json`: `{"files", "rows", "accepted", "duplicates", "rejected", "accounts"}`.

    python3 -m ledgerjob --input <folder> --output <folder>

It prints one summary line and exits 0; a missing input folder exits 2.

- `ledgerjob/reader.py`: finds and reads the bank's files.
- `ledgerjob/transform.py`: checks and normalises one row (`Reject` says why it cannot be used).
- `ledgerjob/job.py`: the run: read, check, de-duplicate, total, write.

Python 3.11, standard library only. Tests: `python3 -m unittest discover -s tests -t .`

## The bank's files

`tx-*.csv` with the header `txn_id,account,date,amount,currency`: `date` is `YYYY-MM-DD`, `amount`
a decimal with a point (`-12.50` is money out), `currency` a three-letter code. Only EUR accounts
exist today; any other currency is rejected as `unsupported_currency`.
