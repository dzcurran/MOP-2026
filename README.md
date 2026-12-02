# MOP2026 dataset — document text downloader

## Overview

This page contains document ids and a script to reconstruct the Motion-Outcome-Prediction (MOP-2026) dataset. 

Dataset details can be found in the paper: Curran D, Frermann L, Hovy E. _A Dataset of Motion-Response Text Pairs from US District Court Cases for Legal Judgment Prediction_. In: Proceedings of the Natural Legal Language Processing Workshop 2026. Budapest, Hungary: Association for Computational Linguistics; 2026. 

This page also contains additional data from our subsequent work: Curran D, Frermann L, Hovy E. _A Study of Data Sources, Performance Gaps and Label Leakage in LJP_. Presented at Jurix 2026 - The 39th International Conference on Legal Knowledge and Information Systems, Toulouse, France, 8-10 December, 2026. 

If you use this dataset in your research, please cite our paper/s as above.

## Files

`MOP2026_dataset_noText.csv` contains every field of the MOP-26 dataset except the document text. Currently the `plain_text` fields are empty. It gives, for each motion and each response, the `pacer_doc_id` — the PACER document identifier — from which the full text can be downloaded from the [CourtListener](https://www.courtlistener.com) RECAP API. 

Configuration details, including the CourtListener API key and user download limits must be set in `config.ini`. The rate limits there are conservative defaults based on CourtListener caps at the time of writing.

All documents were available in RECAP at the time of writing. Their continued availability is not guaranteed.

## Download script

An example script to download the document texts from the CourtListener API is found in `download_text.py`. The script requests documents from the RECAP API in batches of ids, and saves each document's text to a file in `cache/`, recording the outcome for every id in `cache/ledger.csv`. It is resumable: ids already dealt with are skipped. It fetches all motions first, then all responses.

Once the ids have been fetched, a second command assembles the cache and the supplied CSV into the completed dataset, `MOP2026_dataset.csv`. Where no text could be obtained, the text cell carries a marker instead:

| Marker | Meaning |
| --- | --- |
| `[NO_TEXT]` | Document found, but RECAP holds no text for it |
| `[NOT_IN_RECAP]` | Document id not returned by the API |
| `[NOT_FETCHED]` | Not attempted yet, or the last attempt failed |

## Reconstructing the dataset

Clone this repo, in full, into a new subfolder.

Ensure Python 3.8+ and `requests` are installed:

```
pip install requests
```

Then, from this folder:

```
python download_text.py             # download (re-run to resume)
python download_text.py --assemble  # write MOP2026_dataset.csv
```

Progress is printed as it goes, and a summary at the end reports what was retrieved, what failed, and what remains. If the daily cap is reached the script stops and asks you to resume after 24 hours. (Note: At the default download cap rates, reconstruction of the full dataset will exceed 24 hours.)

## Limit download to Jurix cases

A subset of the dataset (N=506) was used in our secondary study of judgment facts, presented at Jurix 2026. These instances are flagged in the 'in_jurix' column. They contain, for each instance, the judgment facts from the ruling.

In order to download _only_ those 506 instance, in `config.ini` change the `jurix_only` flag to `true`.

## Warnings

- **Do not open the CSVs in Excel.** Many `pacer_doc_id` values have leading zeros, which Excel silently strips, and long ids may be converted to scientific notation. Either destroys the ids.
- For the same reason, read the ids as strings, not numbers (`pd.read_csv(..., dtype=str)`).

