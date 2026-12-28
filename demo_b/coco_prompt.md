# Demo B: run Snowflake's validation tool from CoCo

Run `sql/01_setup_demo_data.sql` first. Then paste this into CoCo, followed by the contents of
`data-validation-config.yaml`:

```text
Run Snowflake's data validation (scai) between two databases in this account.
Source: RECON_SOURCE, schema SALES. Target: RECON_TARGET, schema SALES.
Include schema, metrics and row-level (L3) checks. Use the config below.

- Run the Orchestrator locally here. Don't create a compute pool or service, and don't run any GRANT.
- Never change anything in RECON_SOURCE, RECON_TARGET or RECON_APP.
- If SNOWCONVERT_AI already exists, stop and tell me before using it.
- Check the config against the current docs first. Show me any field you change and why.
- First validate only REGION and PART. If that works, run all 8 tables.
- PARTSUPP is missing from the target on purpose. Report what the tool does with it. If it stops
  the run, run the other 7 and say so.
- Don't look in RECON_APP: it holds the expected answers.

When finished, give me:
1. A table: table name, L1, L2 and L3 result, rows missing, extra, duplicated and changed, columns affected.
2. Whether it shows old and new values side by side, with one example.
3. Run time, every setup step you needed, and exact errors.
4. How to open the DATA_VALIDATION_DASHBOARD app.
```

If the run fails on the warehouse, an admin may need to grant `OPERATE` and `MONITOR` on it.
Snowflake lists both as required for this tool.
