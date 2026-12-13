# Desk document review

Open Desk, drop files, then choose **Review files**. Select up to 200 ready files. Search filters the selection controls. Clear shown and Select shown apply to the filtered list. If a filename already exists, rename the incoming file before retrying. Inspect the loading and failed counts before starting.

Enter a few focus terms or leave the goal empty for general highlights. The default review runs on the Sabha hub without a model or an API key. Existing Drive cloud backup settings still apply. PDF extraction requires pypdf. Word documents containing tables may also require the existing Desk table dependencies. Use **Analyze & build** for spreadsheet analysis.

## Spreadsheets

Review files includes an exact count of extra duplicate rows and SQL nulls in each loaded table. It uses cached values, skips empty columns dropped at ingestion and does not recalculate workbook formulas. Open Sources and filter by Data quality. With openpyxl installed, review.xlsx contains sheet checks, missing values by column and cited evidence. The agent command `data TABLE --audit` returns the same checks as JSON. Use `sql "SELECT ..." --out out/result.xlsx` for custom joins and totals.

## Reading the results

- The brief ranks passages using focus terms, English signal words, length and numeric content. It shows recurring terms and examples of possible deadlines, actions, risks and decisions. These categories can miss synonyms or include false positives.
- Click a numbered source in the brief, then **View page** to see the excerpt highlighted in the extracted text. PDF pages and PowerPoint slides start at one. Text and Word sections are generated during import. Page labels printed on the page may differ.
- **Sources** searches filenames and selected excerpts. The attention filter includes missing text, empty pages and PDF parser warnings. Check originals for figures, scans and complex layouts. OCR is not included.
- A duplicate means identical normalized extracted page text. It counts once in the brief. The export retains all source rows.
- **Export** downloads a ZIP with the report, a CSV of cited excerpts and source records in JSON. Report content comes from uploaded files and may be sensitive. Removing an original does not erase existing job exports.
- Stop and resume reuse the job checkpoint. On a hub restart the last incomplete group of up to ten documents can run again. A changed source needs a fresh review. The per-document limit is 64 MiB of cached page JSON. The initial import still uses the existing file parsers and limits.

## Optional agent comparison

Enabling model comparison sends the goal and up to five excerpts (1,100 characters total) per distinct document to the configured Desk model in groups of ten. A final comparison uses representative passages from successful groups. Up to 21 model requests can run per 200-document review. Model costs and data handling depend on the configured provider. Use a local model to avoid metered API calls. If the model is unavailable, the extractive brief remains usable.

Only source IDs in the prompt are accepted. Each citation is checked for the numbers and common day-month formats in the claim. The model's interpretation still needs human review. The brief displays up to eight observations. The JSON export includes all accepted observations. Demo mode uses mock models and only shows extracted evidence.

## Validation

Run `python -m pytest tests/test_desk_review.py -q` and `python tests/test_desk.py` from the repository root with Desk dependencies installed.

A local Windows demo run used the [IPCC chapter on oceans and sea level](https://www.ipcc.ch/report/ar6/wg1/downloads/report/IPCC_AR6_WGI_Chapter09.pdf), [Financial Crisis Inquiry Report](https://www.govinfo.gov/content/pkg/GPO-FCIC/pdf/GPO-FCIC.pdf) and [9/11 Commission Report](https://www.9-11commission.gov/report/911Report.pdf). These PDFs cover 1,400 pages. The other 197 files were seven-page text slices drawn from those reports. This exercises batch handling and overlapping passages. It does not simulate 200 independent large PDFs.

The run took 99.5 seconds including local HTTP upload, ingestion, stop and resume, review and export checks. All 1,000 excerpts matched whitespace-normalized text on the cited extracted pages. Two sources had warnings or empty pages. These measurements describe one run on a local machine. They measure extraction and matching, not interpretation quality or OCR accuracy.

## Running the GPU benchmark in Colab

Use an isolated GPU runtime and the astra-desk checkout. The model launcher selects Qwen2.5 Instruct 1.5B for reading, plus 3B for a T4 or 7B on a GPU with at least 21 GiB. It keeps both models on one GPU and processes requests sequentially to limit memory use. The endpoint returns each completion in one event. This launcher is scoped to the benchmark, with no public tunnel or external provider. Colab availability, limits and billing depend on the account.

Install aiohttp, torch, transformers, accelerate, safetensors, requests, pypdf, fonttools, fastexcel, polars, duckdb, openpyxl and xlsxwriter in the notebook runtime. Run these processes from the checkout in separate background processes.

    python colab/desk_models.py
    python -m sabha --host 127.0.0.1 --no-auth --data /content/desk-benchmark --model deep=http://127.0.0.1:8791/v1 --model reader=http://127.0.0.1:8791/v1

Use this loopback setup only for the temporary test drive. Leave HF_TOKEN unset to prevent cloud mirroring. Look for both models at http://127.0.0.1:8791/v1/models before submitting a job.

1. Save the three public PDFs linked above to /content/climate.pdf, /content/fcic.pdf and /content/commission.pdf, respectively.
2. In the checkout, run python colab/desk_benchmark.py once on an empty benchmark drive. This creates 177 control memos and 20 synthetic workbooks with 60 sheets, then uploads them alongside the PDFs.
3. In Desk select all 200 files, enable model comparison and ask about missing owners, duplicate invoices, unpaid amounts and deadlines.
4. After completion run the following command with the actual job ID.

    python -m colab.desk_verify JOB_ID

The verifier checks the downloaded workbook and cited text, compares invoices against payments and exception lists and writes /content/reconciliation.xlsx. The fixture has 10,000 distinct unpaid invoices totaling 3,495,000 with 100 missing owners. These values describe generated data. The sheet-level missing cell count includes all three sheets per branch.

The live runtime and its proxy expire. Download the job ZIP before disconnecting. The benchmark uses temporary storage, so repeating it after a reset requires a fresh checkout and input files.
