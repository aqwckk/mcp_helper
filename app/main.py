from fastapi import FastAPI

app = FastAPI(title="mcp_helper")


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}
