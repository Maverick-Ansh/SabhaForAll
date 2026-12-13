# Desk document review

Open Desk, drop files, then choose **Review files**. Select up to 500 ready files in Review files. Analyze & build accepts up to 200. Search filters the selection controls. Clear shown and Select shown apply to the filtered list. If a filename already exists, rename the incoming file before retrying. Inspect the loading and failed counts before starting.

Enter a few focus terms or leave the goal empty for general highlights. The default review runs on the Sabha hub without a model or an API key. Existing Drive cloud backup settings still apply. PDF extraction requires pypdf. Word documents containing tables may also require the existing Desk table dependencies. Use **Analyze & build** for spreadsheet analysis.

## Following a finding back to its source

Choose **Review guide** on a finished review. Desk starts a background check on new reviews. Opening the guide also indexes older completed reviews. The first pass can take a while because Desk rereads the originals and builds a searchable SQLite index on the hub.

1. Start with **Coverage** and **Sheet check**. Resolve missing or changed files and count differences before relying on a summary.
2. Select **Repeated row** or **Missing value**, or click an issue count in Sheets. Compare both row numbers and the highlighted cells with the supporting record. Equal values alone cannot establish duplicate payment.
3. For documents, filter by deadline, action, risk or decision. Read the highlighted passage with the surrounding text. Check the original for exceptions, tables and amendments. Search reaches extracted text beyond the brief.
4. Search by a sheet address such as Invoices!D101, a filename, invoice ID or phrase. Unqualified addresses also search text. Select **Copy location** for a reference to share.
5. Use **Ask agent** for a plain-language explanation. The configured model receives the selected evidence and question. It cannot mark a result reviewed. Treat interpretations as suggestions to verify.
6. Add a note and choose **Follow up** or **Mark reviewed**. Reopen a decision to revisit it. The UI shows ten recent changes per item. **Review log** downloads current decisions and unresolved checks as CSV. The job ZIP includes this log once indexing completes.

A match establishes that text or values were found in this source version. It does not establish that the document itself is correct. Originals are hashed at indexing and checked again on opening an item. Changed or unavailable files block review completion for that item. Review notes are job-local, with no individual reviewer identity or formal electronic signature.

Physical row lookup supports XLSX and XLSM worksheets up to 250,000 rows and 1,024 columns. The guide infers headers, ignores fully blank rows and shows named columns. Cell previews and indexed cell values are limited to 500 characters each. Use the original workbook for full values and formulas. Other table formats retain the imported sheet checks. Search covers extracted text, not scanned images. Indexes and notes live with the job on the hub. Download the log before ending a temporary runtime.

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

For up to 200 distinct readable files, model comparison sends up to five excerpts per file (1,100 characters total per file) in groups of ten. Above 200, the reader selects a source ID from each group using one goal-ranked passage per file. The original text is copied directly. If another passage matches at least three distinct goal terms and beats the selection by two or more, Desk uses the strongest goal matches instead. This is a heuristic and can miss other relevant items. The lead compares representative passages in bounded groups. A failed model check leaves source evidence available. Model costs and data handling depend on the configured provider. Use a local model to avoid metered API calls. If the model is unavailable, the extractive brief remains usable.

Only source IDs in the prompt are accepted. Each citation is checked for the numbers and common day-month formats in the claim. The model's interpretation still needs human review. The brief displays up to eight observations. The JSON export includes all accepted observations. Demo mode uses mock models and only shows extracted evidence.

## Validation

Run `python -m pytest tests/test_desk_review.py -q` and `python tests/test_desk.py` from the repository root with Desk dependencies installed.

A local Windows demo run used the [IPCC chapter on oceans and sea level](https://www.ipcc.ch/report/ar6/wg1/downloads/report/IPCC_AR6_WGI_Chapter09.pdf), [Financial Crisis Inquiry Report](https://www.govinfo.gov/content/pkg/GPO-FCIC/pdf/GPO-FCIC.pdf) and [9/11 Commission Report](https://www.9-11commission.gov/report/911Report.pdf). These PDFs cover 1,400 pages. The other 197 files were seven-page text slices drawn from those reports. This exercises batch handling and overlapping passages. It does not simulate 200 independent large PDFs.

The run took 99.5 seconds including local HTTP upload, ingestion, stop and resume, review and export checks. All 1,000 excerpts matched whitespace-normalized text on the cited extracted pages. Two sources had warnings or empty pages. These measurements describe one run on a local machine. They measure extraction and matching, not interpretation quality or OCR accuracy.

## Running the GPU benchmark in Colab

Use an isolated GPU runtime and the astra-desk checkout. The model launcher selects Qwen2.5 Instruct 1.5B for reading, plus 3B for a T4 or 7B on a GPU with at least 21 GiB. Set DESK_GUIDE_8B=1 and install bitsandbytes to use a 4-bit Qwen3 8B lead instead. It keeps both models on one GPU and processes requests sequentially to limit memory use. The endpoint returns each completion in one event. This launcher is scoped to the benchmark, with no public tunnel or external provider. Colab availability, limits and billing depend on the account.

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


## Scale and accuracy benchmark

Run a second, isolated loopback hub on port 8788 with data directory /content/desk-scale, no external sync, and the local reader and deep models on port 8791. Use the same three PDF inputs described above. Install reportlab and python-docx in addition to the benchmark dependencies. From the repository root run these commands in sequence.

    python -m colab.desk_scale upload
    python -m colab.desk_scale run
    python -m colab.desk_scale challenge

The workload nests 300, 400 and 500 documents. It places one active payment hold in each ten-file group and includes superseded amounts, cleared cases and late-page evidence. The 497 generated records are synthetic. The three public reports are background documents. The scorer checks the case ID, amount, date and source in exported observations, plus passage matches and ZIP integrity. The separate lead challenge uses zero to three holds per group and evaluates exact ID sets with noisy versus focused input. Do not treat this as a general accuracy estimate.

### Measured results on the Colab T4

The isolated drive ingested 56,351,604 bytes in 44.62 seconds. The 500-file set included three public PDFs and 497 generated six-section reports in PDF, DOCX, Markdown and plain text. The jobs used nested subsets, so the three runs share many inputs. The reader was Qwen2.5 1.5B Instruct and the lead was Qwen3 8B in 4-bit mode.

| Run | Pages or sections | Job seconds | Reader IDs correct | Exact holds in export | Excerpts matching extracted pages | Guide items |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 300 baseline | 3,182 | 171.18 | Free-form reader | 5/30 | 1,500/1,500 | 1,502 |
| 300 revised | 3,182 | 21.68 | 29/30 | 30/30 | 1,500/1,500 | 1,502 |
| 400 revised | 3,782 | 44.65 | 38/40 | 40/40 | 2,000/2,000 | 2,002 |
| 500 revised | 4,382 | 43.44 | 47/50 | 50/50 | 2,500/2,500 | 2,502 |

Job time excludes upload, ingestion, guide indexing and scoring. These are single runs. The independent challenge shared the GPU during some runs. The revised system selects verbatim passages and applies a goal-term heuristic. The 300-file baseline asked the small model to write observations. Those are different tasks, so the speed and accuracy changes reflect the full pipeline. The score measures field and source matches in exported observations, not the correctness of every model statement. Two original documents triggered coverage warnings at each size. The 400-file lead comparison mixed up months and failed the evidence checks. Its source passages remained available.

The independent lead challenge required exact sets of case IDs from ten files, including groups with no holds and groups with up to three. Noisy first and last excerpts yielded 5/12 correct groups. Goal-ranked passages yielded 10/12 on the same groups and 11/12 on a fresh draw. The fresh draw uses the same generated corpus. This is a controlled retrieval benchmark, not evidence of readiness for unsupervised accounting.
