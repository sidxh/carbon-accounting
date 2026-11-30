# Evaluation guide

How to walk the product in about fifteen minutes, what to expect at each step, and the exact logic, with sources,
behind what you see. Nothing here is hidden behind "the AI decided": where a model is involved the doc says so.

- **App:** https://supplier-carbon-web--fir-testing-f96b1.asia-southeast1.hosted.app
- **Account:** `evaluator1@siddhantxh.com`, password `evaluator1` (also at the top of the [README](README.md)). Sign-in is email and password; sign-up is off.
- **Sample data:** all bills are synthetic. The product offers its own sample pack and sample customer sheet.

## 1. The walk

| # | Do this | Expect |
|---|---|---|
| 1 | Sign in, set up: company, country **Japan**, fiscal year April 2025 to March 2026, one site | Lands on the dashboard. A request is one customer's questionnaire; a year can hold several requests, and a supplier can hold several years |
| 2 | **Bills** page: "Download sample bills to upload", then drop the zip on the page as it is | 31 files read up to 16 at a time, in about 20 seconds. Each shows type, period, quantity and unit |
| 3 | Look at what the pack contains (its `README.txt` lists every file) | A duplicate photo counted once; a PDF; a sideways scan; a fax; hand-written slips (one dated 令和8年); a misprinted total; a missing January |
| 4 | **Questions** (the reconciler) | Asks only about the real gaps: the missing January and the misprinted November bill, one at a time, in your language. Answer in your own words |
| 5 | **Inventory** | Scope 1 and Scope 2 (location and market) by month and fuel. Open any row: the bill with the figure highlighted ("show bill"), the factor with its source and vintage, and `quantity x factor`. Edit a reading and the totals follow |
| 6 | **Questionnaire**: download "Sample questionnaire" (a Japanese buyer's sheet that matches the bills), upload it, fill | The customer's own Excel, answered in place with cell comments citing the source; targets and similar facts the bills cannot give are left highlighted for you |
| 7 | Same page, "No spreadsheet?": open the **CDP SME**, **EcoVadis**, **Higg FEM** packs and the **EU VSME** card | Four different shapes of the same numbers (section 5). VSME downloads EFRAG's official template, filled |
| 8 | **Reduce** | Rooftop solar sized to the site's own use, other levers with sources, tonnes avoided on both Scope 2 bases, payback; "Download recommendations" gives a PDF with a citation per recommendation |
| 9 | **Questionnaire** page, "Download methodology note" | A PDF: narrative, factor table with sources and vintages, the assumptions you gave in chat |
| 10 | Switch language (English, Tiếng Việt, 日本語) | Nav, questions and notes change language; no number changes |

Try Vietnam or Australia as the country on a second year to see the country logic below change the outcome.

## 1b. The range of bills to try

The product's core promise is reading the bills a supplier really has. The sample pack and the golden set cover it,
so feel free to upload your own photos too:

- **Languages:** Japanese, Vietnamese and English. 80 labelled synthetic bills (31 Vietnamese, 42 Japanese, 7 Australian)
  in the style of EVN, Chubu Electric Power Miraiz, Toho Gas, SA Power Retail and local fuel dealers.
- **Formats:** PNG, JPG, PDF, or a zip of them.
- **Paper and digital:** printed, phone photo at an angle, sideways scan, fax, hand-written slips (including Reiwa-era dates).
- **Shapes:** day and night meter registers, two-month city gas, fuels in litres, kilograms or cans, refrigerant certificates.
- **Trouble on purpose:** a misprinted total, a missing month, a duplicate photo, a month that does not fit the pattern.
  Each is caught by a deterministic check and turned into a question, never silently changed.

## 2. How an emission figure is calculated

Plain arithmetic in [`calculator.py`](agent/app/calculator.py), no model: `kgCO2e = quantity x factor`. Everything
interesting is in which factor.

### 2.1 Factor selection hierarchy

[`factor_library.select`](agent/app/factor_library.py) and
[`calculator._choose_with_conversion`](agent/app/calculator.py), in this order:

1. **Geography beats unit.** Try the country's own factors first (`allow_global=False`), in the line's unit and then
   in every other unit that fuel can be converted to (deterministic, in [`units.py`](agent/app/units.py) and
   [`data/factors/ncv/`](data/factors/ncv)). Only if the country has nothing for that fuel does it use the global
   DEFRA or IPCC factor, again in the line's unit first. A national factor in kilograms beats a generic one in the
   line's litres, because the conversion is exact and the geography is not.
2. **Within a country:** a sub-national (regional) factor if the site has a region, else the national one, else global.
3. **Within the chosen set, the vintage:** the same year; else the most recent year before it; else the earliest
   after it. A stale row is never taken when a closer one exists. If the year is not exact, the line says so
   ("2024 factor used as nearest available vintage for 2025").
4. **Electricity has two lines**, location-based and market-based (GHG Protocol Scope 2 Guidance), both shown.
   Market-based walks `supplier_specific`, then `residual_mix`, then falls back to the grid average, and the
   fallback is recorded on the line (`fell_back_to`) and shown.
5. **Refrigerants** need the blend (R-410A, R-32 and so on) and take its GWP; a missing blend is a question to the
   supplier, not a default.
6. A line that cannot be converted or has no factor is **skipped with a reason**, never estimated silently.

### 2.2 How it varies by country

| Country | Grid electricity (location) | Market-based | Fuels | Sub-national |
|---|---|---|---|---|
| **Japan** | MOE / METI national average factor, FY2022 to FY2024 | No residual mix shipped: falls back to the grid, disclosed | Japan MOE calculation factors: light oil, LPG, city gas 13A, gasoline, kerosene | No |
| **Australia** | DCCEEW National Greenhouse Accounts Factors 2024, national and NSW/ACT, VIC, QLD, SA, WA (SWIS), TAS | NGA residual mix factor | NGA 2024: diesel, LPG, natural gas | **Yes**, by the site's state |
| **Vietnam** | MONRE Department of Climate Change national grid factor, 2021 to 2025 | Falls back to the grid, disclosed | No national fuel table: DEFRA 2024, IPCC 2006 | No |
| **Singapore** | Energy Market Authority grid emission factor, 2021 to 2024 | Falls back to the grid | DEFRA, IPCC | No |
| **Thailand** | TGO grid emission factor, 2022 and 2023 | Falls back to the grid | DEFRA, IPCC | No |
| **Indonesia, India** | Indonesia MEMR national grid factor (2022); India CEA CO2 Baseline Database v19 (2022) | Falls back to the grid | DEFRA, IPCC | No |

Why the same kilowatt-hour differs: in the shipped factors, a kWh in South Australia is far cleaner than one in
Victoria or Vietnam. That is the point of picking the factor by country and region, and it is visible in the
inventory row.

Global fallbacks (DEFRA GHG Conversion Factors 2024, IPCC 2006 Guidelines Vol. 2 Ch. 2) carry the biogenic share of
wood and similar fuels separately, outside the scopes, as GHG Protocol requires.

### 2.3 Sources

Every row in [`data/factors/`](data/factors) carries `source_name`, `source_url`, `vintage`, geography and year.

| Factor set | Publisher | Link |
|---|---|---|
| Australia | DCCEEW, National Greenhouse Accounts Factors 2024 | https://www.dcceew.gov.au/climate-change/publications/national-greenhouse-accounts-factors-2024 |
| Japan | Ministry of the Environment, GHG emissions calculation, reporting and publication system | https://policies.env.go.jp/earth/ghg-santeikohyo/calc.html |
| Vietnam | MONRE Department of Climate Change (2022 notice; 2023 letter 1726/BĐKH-PTCBT) | https://dcc.mae.gov.vn/Pages/chi-tiet-tin-DCC.aspx?ItemID=3505 |
| Singapore | Energy Market Authority | https://www.ema.gov.sg/resources/singapore-energy-statistics/chapter2 |
| Thailand | Thailand Greenhouse Gas Management Organization | https://thaicarbonlabel.tgo.or.th/ |
| Indonesia | Ministry of Energy and Mineral Resources | https://gatrik.esdm.go.id |
| India | Central Electricity Authority | https://cea.nic.in/cdm-co2-baseline-database/?lang=en |
| Global fuels and GWPs | UK Government GHG Conversion Factors 2024 (IPCC AR5 GWP-100) | https://www.gov.uk/government/collections/government-conversion-factors-for-company-reporting |
| Global fuels | IPCC 2006 Guidelines, Vol. 2 | https://www.ipcc-nggip.iges.or.jp/public/2006gl/vol2.html |
| Energy content for fuels (kWh, MJ answers) | EFRAG VSME Digital Template 1.3.0, Fuel Conversion Parameters | https://xbrl.efrag.org/downloads/vsme/VSME-Digital-Template-1.3.0.xlsx |

Status, stated plainly: values were transcribed from these public sources. On 2026-11-30 every row that had been
marked `VERIFY` (22) was checked against the official publication: 10 matched, 11 were corrected (for example Japan's
grid factor to 0.423 for FY2023 and FY2024, Japanese city gas to 2.05 kg/m3, Vietnam 2024 to 0.6187, Singapore 2023
and 2024 to 0.412 and 0.402, coal to the industrial grade), and one is marked `NOT VERIFIED` (Indonesia publishes
per grid system, not a national value). Each checked row's notes name the source and the old value.

## 3. Checks on the bills

A bill is tested against itself before any number is used ([`checks.py`](agent/app/checks.py)):

1. **Index**: meter readings times multiplier must reproduce the printed quantity within 0.5 % or one unit.
2. **Price**: amount divided by quantity must sit inside the country's plausibility band for that fuel
   ([`price_bands.csv`](data/price_bands/price_bands.csv): Vietnam, Japan and Australia; an analyst-set envelope,
   labelled so). Only applied to a bill with a single energy line.
3. **Season**: a month far from the carrier's own pattern.
4. **Gaps and duplicates**: a missing month in a periodic carrier (electricity, gas, LPG, steam, cooling), and the
   same bill photographed twice ([`reconcile_tools.py`](agent/app/reconcile_tools.py)).

A failure becomes a question, with a suggested corrected quantity; the supplier decides.

## 4. Reductions: the solar fallback hierarchy

[`services.build_advice`](agent/app/services.py), [`solar.py`](agent/app/solar.py), [`advisor.py`](agent/app/advisor.py).
Nothing is exported in the model: solar is **sized to what the site uses, never to what the roof could make**.

**Where the sunshine and roof figure comes from, in order:**

1. **Google Solar API, building insights** at the site's coordinates (address typed with Places suggestions, or pasted
   coordinates). It returns the roof area and panel layouts with yearly kWh. The layout whose AC output (DC x 0.85)
   still fits the site's use is chosen; if even the smallest layout exceeds use, generation is capped at use; if the
   roof is the limit, we say so. Labelled "Google Solar API".
2. **PVGIS (EU Joint Research Centre), ERA5 irradiance**, when Google has no roof data (a 404, which is the case for
   Vietnam). Yield is kWh per kWp per year, 14 % losses, optimal tilt. It needs a roof area, so:
3. **Ask for the roof area.** With it: usable kWp = roof area x 60 % usable x 0.2 kWp per m2, capped at what the site
   uses. Without it, no solar number is shown, only a prompt. Labelled "EU JRC PVGIS", with the assumption printed.
4. If neither source has data, solar is marked unavailable and the other levers still show.

The result always says which of 1 or 2 it used (`precision`), so a measured figure is never passed off as an estimate.

**Cost and payback:**

- **Tariff:** the supplier's own bills first (average price per kWh over bills with one electricity line, all-in,
  one currency); else the middle of the country price band, described as such.
- **Installed cost:** [`solar_costs.csv`](data/levers/solar_costs.csv) per kWp for Vietnam, Japan, Australia. These are
  analyst estimates, labelled so. No installed cost or no matching currency means no payback is shown, with a note.

**Other levers** ([`levers.csv`](data/levers/levers.csv)), each shown as a range, only when the inventory has
something for it to act on:

| Lever | Acts on | Source |
|---|---|---|
| LED lighting retrofit | Electricity | US DOE, Consumer guide to energy-efficient lighting |
| Compressed-air leak repair | Electricity | US DOE, Minimize compressed air leaks (tip sheet) |
| Refrigerant leak checks and repair | Refrigerant Scope 1 | US EPA, Stationary refrigeration leak repair |
| Switch LPG heating to electric | LPG Scope 1, **net of the extra electricity at your grid factor**; shown as not beneficial where the grid is too carbon-heavy | Analyst estimate, calculation shown |
| Renewable certificates | Market-based Scope 2 only | I-REC Standard |

Electricity-side options draw on the same kWh, so together they cannot cut more than Scope 2 itself; the screen and
the PDF use the same rule ([`advisor.scenario`](agent/app/advisor.py)).

## 5. The four default questionnaires

Every bank in [`data/questionnaires/`](data/questionnaires) lists the publisher's numbering and wording, a version
and source URL, and for each question the field in our data that answers it (or `null`, meaning "answer in the portal").
All four read the same facts ([`facts.py`](agent/app/facts.py)), so the numbers agree across them.

| | **CDP SME** | **EcoVadis** | **Higg FEM** | **EU VSME** |
|---|---|---|---|---|
| Publisher | CDP | EcoVadis | Cascale (Higg Index), answered on Worldly | EFRAG |
| Scope | Climate module 20 plus identification questions | Carbon metrics in Environment (Energy Consumption and GHGs) | Energy Use and GHG section, 2025 | Modules B1 (basis for preparation) and B3 (energy and GHG) |
| Delivery | Portal: we give an **answer pack** | Portal: **answer pack** | Portal: **answer pack** | **Excel**: we fill EFRAG's official template |
| Wording | Verbatim from CDP's guidance PDF | Metric names as EcoVadis prints them, never as numbered questions; the rest labelled as topics | Verbatim, with Cascale's Ref IDs | Verbatim labels from the template, filled through its named ranges |
| Questions in our bank | 20 (14 answerable from bills, 6 for the portal) | 8 | 13 (8 answerable, 5 for the portal) | 13 (12 filled, 1 left for you) |
| What differs | Scope 1, Scope 2 on both bases, verification status, year-on-year, allocation to the requesting customer | Scope 2 as **two** metrics since 7 May 2026; scored on the **evidence behind** the answer, so the pack lists the document to attach | Wants **quantities by source** (it computes emissions itself, converts to MJ and uses IPCC AR6 GWPs, so its result differs slightly from ours, and the pack says so); verified on site, so the pack lists invoices to bring | The template computes its own validation; we keep its dropdowns, protection and formulas and set recalculate-on-open |
| Version and source | 2024 SME Questionnaire and Reporting Guidance, v1.0 (30 April 2024) <https://cdn.cdp.net/cdp-production/comfy/cms/files/files/000/009/090/original/CDP_2024_SME_Questionnaire_-_PDF_export.pdf> | Methodology Updates Q1 2026, release 32.9 <https://support.ecovadis.com/hc/en-us/articles/34621845310994-Methodology-Updates-Q1-2026> | Higg FEM 2025 Question by Question Guidance <https://howtohigg.cascale.org/higg-index-tools/higg-fem/higg-fem-2025-question-by-question-guidance/energy-use-ghg-2025/> | VSME Digital Template 1.3.0 (MIT licence) <https://xbrl.efrag.org/downloads/vsme/VSME-Digital-Template-1.3.0.xlsx> |

A third mode covers a customer's **own spreadsheet**: its shape is read per row, a model maps only the wording to a
field, and code writes the number, a source comment and a highlight on anything left to the supplier
([`agents/harvest.py`](agent/app/agents/harvest.py), [`agents/filler.py`](agent/app/agents/filler.py)). The
"sample customer questionnaire" on the page is a bilingual Japanese and English one.

Three rules visible in all of them: a **wrong number** (a cell holding a figure different from the arithmetic) and an
**unsafe fill** (a cell that should have been left to the supplier but was answered) must both be zero; a question we
cannot answer from bills is never answered; a figure that needs the supplier's confirmation is marked yellow.

## 6. Measured results

All reproducible from the repo (commands in [README.md](README.md)); figures from the last run.

| Measure | Result |
|---|---|
| Automated tests | 248 (`pytest -m "not slow"`), none need a network or a model |
| Pack bills read correctly (the 31 Japanese sample files) | 31 of 31 (a regression check on clean synthetic bills, not a measure of accuracy; see 6b) |
| Golden-set core field accuracy (energy type, quantity, unit, period) | 100 % (target at least 90 %). The set is synthetic and was tuned against, so this is a regression gate only; the held-out numbers are in 6b |
| Quantity box overlap with the labelled box | IoU of 0.5 or better on 86.7 % of images, mean 0.71 |
| Wrong readings turned into a question (539 held-out documents, first read) | 11 of 15 (the other 4 are the silent errors in 6b); 15 % of correct bills still get a question |
| Same total per fuel when a document is read twice | 526 of 539 (97.6 %) |
| Questionnaire cells filled, our five sheets (CDP SME, EFRAG VSME, three bespoke) | 41 of 41 correct offline and with the live model; 0 wrong numbers, 0 unsafe fills |
| Questionnaire cells, 10 real buyer workbooks found online (Tokai Rika, KDDI, Meidensha, Welsh Government, US auto Suppliers Partnership, Ahold Delhaize, NZ MFAT, Emitwise, Sustainability Advantage, hotel tool), live model | Buyer's own entries and formulas kept 87 of 87; questions we cannot answer left alone 150 of 158; known figures placed 2 of 23 numbers and 5 of 19 texts (the rest left for the supplier); 8 cells written where they should not be (3 right number one column off in multi-column calculators, 3 answers on the wrong question, 1 revenue in VND under a yen question, 1 sentence instead of a dropdown entry). Complex buyer calculators are the weak spot |
| Bill to CO2e end to end (v4 held-out bills: reading, unit conversion, factor choice, arithmetic) against an independent calculation from the label | 122 of 129 computable bills within 1 %; in the countries the factor library covers (JP, VN, TH, SG, ID, IN, AU; 87 bills) 78 within 1 %, 5 asked about, 3 silently off (all reading cases), 1 without a factor. Bills from other countries have no grid factor in the library and are not computed |
| Supplier questions on generated supplier years with planted problems (no model; `scripts/bench/reconcile_bench.py`) | missing months, duplicate bills, x10 and /10 slips, generator hours, hard-to-read bills, meter mismatches, bills outside the year: 400 of 400 caught; a duplicate read 1 kWh differently 50 of 50; a x3 slip without meter readings 46 of 50; a x1.5 slip 1 of 50 (inside normal monthly variation); 1 false alarm in 100 clean years (a genuine 2.6x summer peak) |
| A large supplier's year: 120 held-out documents, 16 in flight, nothing cached | 74 s in all, 0 failures, median 8.4 s and p95 12.4 s per document |
| The 31-bill Japanese pack, nothing cached (Gemini 4 Hydrogen, measured by script, 2026-11-29/30) | 19 to 23 s with 16 in flight (three runs); 29 s with 8; 54 s with 4; 27 s with 31 |
| One bill read by Gemini 4 Hydrogen | Median 7.8 s, p95 16 s (539 held-out documents, second read) |

The golden set is synthetic and drawn by [`data/golden/render.py`](data/golden/render.py), with its ground truth in
`labels.json`; the Japanese pack has its own, in `labels_pack.json`, kept apart so the accuracy gate is not held to the hard
cases. The extractor is scored by [`scripts/eval_extraction.py`](agent/scripts/eval_extraction.py), the
questionnaire filler by [`scripts/eval_questionnaires.py`](agent/scripts/eval_questionnaires.py).

## 6b. Held-out bill-reading benchmark

The "100 %" above was measured on bills we drew ourselves and tuned the reader against, so it says little about bills
we have never seen. It is replaced by benchmarks of real-world documents that are labelled, frozen, and only then read.
Code in [`agent/scripts/bench/`](agent/scripts/bench/) (`run_v3.py`, `build_v3.py`, `build_v4.py`); data (not
committed: third-party images, kept for private evaluation) in `data/bench/`. None of it is a real NetZero customer's bill.

**What counts as a mistake.** A *silent* error is a bill whose energy type, quantity or unit is wrong and which the
product does not turn into a question (the line's own confidence below 0.7, or a failed self-check), or a non-bill
(a page with no consumption on it: a payment receipt, a money-only page, a water or phone bill) given a confident
figure. A wrong figure that becomes a question is not silent: the supplier sees it with the bill. Intervals are Wilson
95 %, per document.

### The current test (v4): 539 documents nothing was tuned on

**The data.** Found by image and PDF search in 30+ countries (8,708 hits, 4,085 new distinct images, none a copy of an
earlier benchmark image), screened by eye, and kept only if the bill's layout was new to us: 539 documents, 415 bills
and 124 non-bills, from 49 countries and 520 layouts; 92 business bills (demand charges, high voltage, company
accounts), 31 PDF files; 239 public images of real customers' bills and 176 issuer sample bills. Japan 40 bills;
Vietnam 1 (Vietnamese bills are covered by the earlier round below).

**Labels.** Two Claude readers labelled every document independently, one blind to the other, before any Gemini model
saw it; they agreed on 96 % (563 of 586 candidates). Each disagreement was settled against the bill (printed totals,
meter arithmetic) or the document was dropped (4). The set and its labels were fingerprinted (`35e743e260f9d351`) and
the rules written down (`PREREG_v4.md`) before reading.

**Result.** Read by the deployed reader (Gemini 4 Hydrogen, thinking low, one reader):

| | Bills fully right | Bills silently wrong (strict) | Bills silently wrong (total per fuel) | Non-bills given a false figure | Median / p95 per document |
|---|---|---|---|---|---|
| **First read** (pre-registered, code as deployed on 29 Nov) | **405/415 (97.6 %, CI 96-99 %)** | 7/415 (1.7 %, CI 0.8-3.4 %) | **2/415 (0.5 %, CI 0.1-1.7 %)** | 2/124 (1.6 %) | 8.8 / 78 s |
| Second read, after the unit fix below | 402/415 (96.9 %) | 10/415 (2.4 %, CI 1.3-4.4 %) | 3/415 (0.7 %, CI 0.2-2.1 %) | 3/124 | 7.8 / 16 s |

*Strict* is the pre-registered rule: every line must match the label row for row. *Total per fuel* asks whether the
amount of each fuel on the bill is right. Most strict errors are the same consumption split differently: the reader
listed sub-periods or tariff rows where the label has one total, or the reverse (19 + 5 = 24 kWh; 377 + 497 + 159 =
1,033 kWh; 12,192 + 69,888 = 82,080 kWh). What remains is real: an extra line taken from a previous month's receipt
stub printed on the same page, a missed second LPG line, a gas slip read as city gas where the label says LPG (the
type is not printed), and one Turkish bill read as 414.6 kWh instead of 790.9. Non-bills: last year's figure on a
Korean payment slip, and a month taken from a 12-month history table. The two reads differ by normal read-to-read
variation; one of the second read's extra "non-bill" errors is a therms bill we mislabelled, read correctly.

By slice (first read, total per fuel): business 0 of 92 silent, household 2 of 323; photos and scans 2 of 123,
digital bills 0 of 292; 15 % of bills had at least one correct line the supplier is still asked to confirm.

**Units the product did not keep.** 34 further bills print only therms, CCF, gallons or MJ. On the first read the
model converted them itself (24 of 26 right, one silently wrong: 33.25 CCF taken as 33.25 m3). The reader now copies
the printed unit and code converts it with fixed factors (`PRINTED_UNIT_CONVERSIONS` in the extractor); on the second
read 34 of 34 kept the printed unit and 33 of 34 copied the printed figure exactly.

### The earlier round (v3): 128 held-out documents, three readers compared

417 documents (330 bills, 87 non-bills, 16 countries); 128 set aside as the test (fingerprint `a3c232578abf8b91`),
labelled by one Claude labeller with arithmetic checks, read once per reader:

| Reader | Bills fully right | Bills silently wrong | Non-bills given a false figure | Median / p95 per bill |
|---|---|---|---|---|
| Gemini 3.5 Flash-Lite (the old reader) | 78/86 (90.7 %) | 5/86 (5.8 %, CI 3-13 %) | 5/42 | 3.6 s |
| **Gemini 4 Hydrogen, thinking low** | **83/86 (96.5 %, CI 90-99 %)** | **1/86 (1.2 %, CI 0-6 %)** | **1/42** | **7.9 / 20 s** |
| Gemini 4 Argon, thinking high | 83/86 (96.5 %) | 1/86 (1.2 %) | 1/42 | 35 / 106 s |
| Hydrogen, Argon re-reading doubtful bills | 83/86 (96.5 %) | 1/86 (1.2 %) | 1/42 | 32 / 111 s |

A second Claude reader, blind to the labels, agreed with all 35 of 35 bills in a random 50-document sample of this test.

**Why one reader.** A second reader only helps when it catches an error the first one made and the checks did not.
On the v3 test it was called on 59 % of documents and changed no silent outcome; on development (870 reads) it removed
one bill error and added 34 needless questions, at four times the time per bill. The product reads with Hydrogen alone;
the second-reader code stays, off (`VERIFY_MODEL`).

**What was changed, from development documents only** (the 290 v3 development documents; never from a test):
- a figure from a document the reader itself calls "not energy", or of type "other", is always a question;
- a meter register running backwards (solar export, net metering) fails the meter check and asks for the electricity
  bought from the grid;
- a quantity whose meter readings differ from it by exactly one digit is a question even when a per-register figure
  agrees;
- energy exported to the grid is never consumption, gas is read in the unit it is billed in, and an image holding
  several bills or months gives one line each;
- printed units the inventory does not keep are copied as printed and converted in code. On development the unit fix
  changed nothing (bills silently wrong 2 of 244 before and after);
- a bill whose billing period is not printed (no dates, or no year) was dropped without a question (22 of the 539 v4
  documents, found by the end-to-end check); it is now kept in the reporting year at low confidence, so it is asked about;
- LPG billed in m3 (Japanese LP gas: 1 kg = 0.502 m3, MOE manual) and natural gas billed in kWh (DEFRA 2024 gross CV
  factor) now convert to a factor; before, those bills had no CO2e figure.

The 31-bill Japanese sample pack reads 31 of 31 with Hydrogen in about 20 s with 16 bills in flight (54 s with four).

**What it does not show.** Labels are by Claude models (two independent readers on v4), not by people. Household bills
still outnumber business bills about 3 to 1; Vietnam is in v3, not v4. "Silently wrong" is 2 to 3 bills in 415 by total
per fuel (under 1 %) and 7 to 10 row by row (about 2 %); it is not zero.

## 7. What we do not claim

- Bill reading is measured on public images of real bills and issuer samples, not on NetZero customers' bills; labels
  are by Claude models, and on 415 held-out bills 2 to 3 were silently wrong by total per fuel (under 1 %) and 7 to 10 row by row
  (about 2 %), not zero.
- The synthetic demo bills are synthetic, so no real supplier's data has gone through this.
- Factors are transcribed from public sources and were checked against them on 2026-11-30 (one Indonesian row is
  still unverified); grid factors exist only for JP, VN, TH, SG, ID, IN and AU, with global fuel factors elsewhere.
- Real buyer questionnaires with complex calculator layouts are mostly left for the supplier to complete; in 10 real
  workbooks 8 cells were written where they should not have been.
- Price bands and solar installed costs are analyst estimates.
- Scope 3 is out of scope. Product footprints (PACT, Catena-X) are out of scope.
- Buyer portals (Secaro, Project Gigaton and similar) are not integrated; the answer pack carries the same numbers.
