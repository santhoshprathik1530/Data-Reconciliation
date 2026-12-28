# Data-Reconciliation

Checks whether a database migrated to Snowflake matches the original, and shows where it doesn't:
whole database, then table, column and row.

There are two demos on the same dummy data:

- **Demo A**: our own Streamlit app (`app/`)
- **Demo B**: Snowflake's own validation tool, `scai` (`demo_b/`)

## Set up Demo A

You need a role that can create databases, read `SNOWFLAKE_SAMPLE_DATA` and use a warehouse. Use the same
role for every step: the app runs with that role alone, not with your secondary roles.

1. **Create the dummy data.** Run all of `sql/01_setup_demo_data.sql`. It ends by listing the planted mistakes.
2. **Deploy the app.** Follow the three steps in `sql/02_deploy_app.sql`.
3. **Use it.** Open `DATA_RECONCILIATION` under Streamlit in Snowsight and click **Compare**. You see:
   - **The whole database:** whether it matches, and the status of every table.
   - **One table:** click its name to see each check and whether it passed.
   - **Side by side:** source and target rows lined up, showing only differences or all rows.
4. **Check it (optional).** `sql/03_check_demo_result.sql` confirms that every planted mistake was found.

`sql/99_cleanup.sql` removes everything.

## Set up Demo B

Follow `demo_b/coco_prompt.md`.

## What the target gets wrong on purpose

| Table | Planted mistake |
|---|---|
| REGION, NATION, SUPPLIER | None: must pass |
| PARTSUPP | Not migrated |
| PART | Prices rounded |
| CUSTOMER | Names cut short for one segment; NULL comments became empty text |
| ORDERS | One day of orders lost; `O_SHIPPRIORITY` changed from number to text |
| LINEITEM | One day of shipments loaded twice |

## How the app compares

1. Pairs tables by name and compares columns and types.
2. Compares row counts, column totals and a fingerprint of the whole table.
3. Only where those differ, compares rows by key, then each column.

Things to know:

- **Keys matter.** A wrong key gives wrong results. Without a key, the app reports how many rows have no
  identical twin, but not which column changed.
- **Repeated keys** are paired in a fixed order. If the repeated rows also differ from each other, a row can be
  paired with the wrong copy and shown as changed.
- **Different types** (number and text, for example) are compared as text.
- **The side-by-side view reads the live tables**, up to 1,000 rows at a time. If the tables changed after the
  comparison, it can disagree with the saved checks.
- **Client data is visible in the app.** Anyone who can open it sees rows with the app owner's access. It saves
  counts, totals and each column's lowest and highest values in `RECON_APP.RESULTS`, but no rows.

## Tests

The tests run the setup script, the comparison and the app page against a local Snowflake emulator:

```bash
pip install fakesnow pytest streamlit==1.50.0
pytest
```

The emulator has no `HASH_AGG`, so the tests replace it. They don't prove behaviour or speed on real Snowflake.
