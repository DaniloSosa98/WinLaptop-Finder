# WinLaptop Finder

[Open the live app](https://rpa-final-assignment-danilo-sosa.streamlit.app/) · [View the GitHub repository](https://github.com/DaniloSosa98/WinLaptop-Finder)

WinLaptop Finder helps buyers compare Windows laptops sold in the United States. Enter a budget, choose a workload, and set preferences for screen size, battery life, and brands. The app returns up to three or five matches with scores and a summary you can copy and share.

## Try a search

1. Select **Gaming**, enter a **$1,500** budget, and choose **Mostly Plugged In**.
2. Leave screen size and brands unrestricted, then search for the top three laptops.
3. Switch between **Highest Rated** and **Best Value** to see how price affects the ranking.

To try the catalog alone, turn off live prices and ratings, lab reviews, and Gemini explanations. No API keys are required for a manual catalog search.

## How recommendations work

- **Filtering:** Python checks the operating system, condition, catalog price, screen size, brand, and hardware requirements. The app excludes refurbished laptops by default.
- **Ranking:** Python scores eligible configurations based on hardware, portability, battery life, and available ratings. The selected workload and battery preference determine how much each factor counts.
- **Optional lookups:** SerpApi retrieves US retail offers, customer ratings, and links to lab reviews for shortlisted laptops.
- **Optional AI assistance:** Gemini (`gemini-3.5-flash-lite`) can fill in the form from a written request and explain trade-offs. Python determines which laptops qualify.

The app filters by catalog price before checking live offers, so it can miss a recent discount. Confirm the exact configuration, full purchase price, and availability with the retailer before buying.

## Project structure

| File | Purpose |
| --- | --- |
| `app.py` | Streamlit interface, input validation, filtering, scoring, external lookups, and shareable results |
| `laptops.csv` | 75 US catalog entries, including non-Windows and refurbished records used to test the filters |
| `requirements.txt` | Python dependencies |
| `.streamlit/config.toml` | Streamlit theme and interface settings |

## Run locally

Install Python and Git, then clone the repository. If you downloaded a ZIP, extract it and open a terminal in the folder containing `app.py` instead.

```bash
git clone https://github.com/DaniloSosa98/WinLaptop-Finder.git
cd WinLaptop-Finder
```

### Windows PowerShell

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m streamlit run app.py
```

### macOS or Linux

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m streamlit run app.py
```

Open the local URL printed in the terminal, usually [http://localhost:8501](http://localhost:8501). Press **Ctrl+C** in the terminal to stop the server.

## Optional API keys

Add only the keys you need to `.streamlit/secrets.toml`:

```toml
GEMINI_API_KEY = "your-gemini-key"
SERPAPI_API_KEY = "your-serpapi-key"
```

Alternatively, use the same variable names in a `.env` file beside `app.py`. Restart Streamlit after adding keys, then enable the features you want in the app.

**Never commit API keys.** Before pushing to GitHub, make sure your `.gitignore` includes:

```gitignore
.env
.streamlit/secrets.toml
.venv/
__pycache__/
```

## Deploy on Streamlit Community Cloud

1. Push the project files to GitHub without the local secrets or virtual environment.
2. Open [Streamlit Community Cloud](https://share.streamlit.io/) and create an app from the GitHub repository.
3. Select the `main` branch and set the entry point to `app.py`.
4. For optional integrations, paste the TOML settings above into **Secrets** using your own keys.
5. Deploy the app and run the sample search to check that the catalog loads.
