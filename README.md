PDM Web - Run Instructions (Windows / PowerShell)

1) Create or recreate the virtual environment
   cd d:\PDM_Web
   py -3.14 -m venv venv

   If you already have a broken venv:
   deactivate
   Remove-Item -Recurse -Force .\venv
   py -3.14 -m venv venv

2) Activate the venv
   .\venv\Scripts\Activate.ps1

3) Install dependencies
   python -m pip install --upgrade pip
   python -m pip install Flask waitress

4) Run the app
   python app.py

5) Open in browser
   http://127.0.0.1:5000

Notes
- The server base path defaults to D:\RM2000. You can override with:
  $env:PDM_BASE="D:\YourPath"
- If you use waitress (default), you must restart the server after code changes.
