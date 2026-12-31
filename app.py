"""
Compatibility entrypoint for the Barangay Bayog Health Center System.

The production application lives in `main.py` (FastAPI + dual-mode MySQL/SQLite).
Keeping this lightweight wrapper allows `python app.py` or `uvicorn app:app` to
work seamlessly without maintaining a separate legacy codebase or hardcoded secrets.
"""

from main import app

if __name__ == "__main__":
    import uvicorn

    print("Starting Barangay Bayog Health Center (FastAPI) at http://localhost:8000")
    print("Swagger UI available at http://localhost:8000/docs")
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=False)
