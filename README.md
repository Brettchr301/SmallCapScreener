# SmallCapScreener

Full-stack small-cap stock screener. FastAPI backend handles data and screening logic, React frontend provides the UI.

## Structure

- `backend/` - FastAPI app with SQLite database, screening filters
- `frontend/` - React + Vite UI
- `start.bat` - Launches both servers

## Requirements

- Python 3.10+
- Node.js 18+

## Getting started

Backend:
```bash
cd backend
pip install -r requirements.txt
python main.py
```

Frontend:
```bash
cd frontend
npm install
npm run dev
```

Or just run `start.bat` to launch everything.
