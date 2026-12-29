-- Step 1: run this line, then upload the 3 files from the app/ folder into the stage:
--   Snowsight > Catalog/Data > RECON_APP > RESULTS > Stages > APP_FILES > "+ Files"
CREATE STAGE IF NOT EXISTS RECON_APP.RESULTS.APP_FILES;

-- Step 2: check that streamlit_app.py, recon.py and environment.yml are all listed.
LS @RECON_APP.RESULTS.APP_FILES;

-- Step 3: replace YOUR_WAREHOUSE, then run. Files are copied once, so after
-- uploading a changed file, run this step again.
CREATE OR REPLACE STREAMLIT RECON_APP.RESULTS.DATA_RECONCILIATION
  FROM '@RECON_APP.RESULTS.APP_FILES'
  MAIN_FILE = 'streamlit_app.py'
  QUERY_WAREHOUSE = YOUR_WAREHOUSE
  RUNTIME_NAME = 'SYSTEM$WAREHOUSE_RUNTIME'
  TITLE = 'Data Reconciliation';
ALTER STREAMLIT RECON_APP.RESULTS.DATA_RECONCILIATION ADD LIVE VERSION FROM LAST;
