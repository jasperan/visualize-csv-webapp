import json
import pickle
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import requests
import pandas as pd


def chat_with_data(question, df, ollama_url, model, column_info=None):
    """Use Ollama to answer a natural-language question about a DataFrame.

    The LLM generates Pandas code, which is executed safely against the data.
    Returns a dict with 'answer', optional 'code', optional 'table', and optional 'chart'.
    """
    columns_desc = []
    for col in df.columns:
        dtype = str(df[col].dtype)
        sample = df[col].dropna().head(3).tolist()
        columns_desc.append(f"  - {col} ({dtype}): sample values {sample}")
    columns_text = "\n".join(columns_desc)

    stats_text = str(df.describe(include='all').to_string())

    prompt = f"""You are a data analyst assistant. The user has uploaded a CSV with {len(df)} rows and {len(df.columns)} columns.

Columns:
{columns_text}

Summary statistics:
{stats_text}

User question: {question}

Respond with a JSON object containing:
- "answer": A clear, concise natural-language answer to the question.
- "code": (optional) Python/Pandas code that computes the answer. The DataFrame is available as `df`. Only use pandas and numpy (imported as pd and np). Do NOT use print(). Assign the final result to a variable called `result`.
- "chart": (optional) A Plotly chart specification as a JSON object with "type" (histogram/scatter/bar/line/pie), "title", "x" (column name or list), "y" (column name or list, if applicable). Only include if a visualization would help answer the question.

Respond ONLY with valid JSON. No markdown fences, no explanation outside the JSON."""

    try:
        response = requests.post(
            f"{ollama_url}/api/chat",
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "think": False,
                "options": {"temperature": 0.1, "num_predict": 2048},
            },
            timeout=120,
        )
        response.raise_for_status()
        content = response.json().get("message", {}).get("content", "")
    except requests.exceptions.ConnectionError:
        return {
            "answer": "Cannot connect to Ollama. Make sure it's running at " + ollama_url,
            "error": True,
        }
    except Exception as e:
        return {"answer": f"LLM request failed: {str(e)}", "error": True}

    # Parse LLM response
    parsed = _extract_json(content)
    if not parsed:
        return {"answer": content.strip(), "raw_response": True}

    result = {"answer": parsed.get("answer", content)}

    # Execute generated code if present
    code = parsed.get("code")
    if code:
        result["code"] = code
        exec_result = _safe_exec(code, df)
        if exec_result.get("error"):
            result["exec_error"] = exec_result["error"]
        elif exec_result.get("result") is not None:
            val = exec_result["result"]
            if isinstance(val, pd.DataFrame):
                result["table"] = {
                    "columns": val.columns.tolist(),
                    "rows": val.head(50).values.tolist(),
                }
            elif isinstance(val, pd.Series):
                result["table"] = {
                    "columns": [val.name or "value"],
                    "rows": [[v] for v in val.head(50).tolist()],
                }
            else:
                result["computed"] = str(val)

    # Pass through chart spec if provided
    if parsed.get("chart"):
        result["chart"] = parsed["chart"]

    return result


def _extract_json(text):
    """Extract a JSON object from LLM output, handling markdown fences."""
    text = text.strip()
    # Remove markdown code fences
    text = re.sub(r'^```(?:json)?\s*', '', text)
    text = re.sub(r'\s*```$', '', text)
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Try to find JSON object in the text
        match = re.search(r'\{[\s\S]*\}', text)
        if match:
            try:
                return json.loads(match.group())
            except json.JSONDecodeError:
                pass
    return None


# Plain value builtins that ordinary pandas code relies on (len, int, sum, ...).
# Deliberately excludes type/getattr/open/__import__/eval/exec.
_SAFE_BUILTINS = {
    name: getattr(__builtins__, name) if not isinstance(__builtins__, dict) else __builtins__[name]
    for name in (
        'abs', 'all', 'any', 'bool', 'dict', 'enumerate', 'filter', 'float',
        'int', 'isinstance', 'len', 'list', 'map', 'max', 'min', 'range',
        'reversed', 'round', 'set', 'sorted', 'str', 'sum', 'tuple', 'zip',
        'None', 'True', 'False',
    )
}


_CODE_RUNNER = Path(__file__).with_name('code_runner.py')
_EXEC_TIMEOUT_SECONDS = 10
_MAX_RUNNER_OUTPUT = 1024 * 1024
# Scrubbed environment for the runner: no inherited secrets (ORACLE_*, SECRET_KEY, ...).
_RUNNER_ENV = {
    'OPENBLAS_NUM_THREADS': '1',
    'OMP_NUM_THREADS': '1',
    'MKL_NUM_THREADS': '1',
}


def _safe_exec(code, df):
    """Execute model-written pandas code in an isolated interpreter.

    The text blocklist below is only a first filter. The security boundary is
    ``services/code_runner.py``: a separate ``python -I`` process with a scrubbed
    environment, a throw-away working directory, resource limits, a wall-clock
    timeout and an audit hook that refuses process creation, network access and
    file writes. The code never runs inside the Flask worker.
    """
    # Block dangerous patterns — strings and regex for whitespace-insensitive matching
    forbidden_strings = [
        'subprocess', 'shutil', 'pathlib', 'importlib',
        '__import__', '__builtins__', '__globals__', '__subclasses__',
        'getattr', 'setattr', 'delattr', 'globals', 'locals',
        'breakpoint', 'compile',
    ]
    forbidden_patterns = [
        r'import\s+os', r'import\s+sys', r'from\s+os', r'from\s+sys',
        r'eval\s*\(', r'exec\s*\(', r'open\s*\(',  r'(?<![\w.])type\s*\(',
        r'\.to_csv', r'\.to_excel', r'\.to_parquet', r'\.to_json\s*\(',
        r'\.to_file', r'\.save\s*\(', r'\.write\s*\(',
        r'read_csv\s*\(', r'read_excel', r'read_parquet', r'read_json\s*\(',
        r'read_sql', r'read_html', r'read_fwf',
        r'__\w*__',
    ]

    for f in forbidden_strings:
        if f in code:
            return {"error": f"Blocked: code contains '{f}'"}
    for pattern in forbidden_patterns:
        if re.search(pattern, code):
            return {"error": f"Blocked: code matches forbidden pattern"}

    request = pickle.dumps({
        "code": code,
        "df": df,
        "builtins": sorted(_SAFE_BUILTINS),
    })
    with tempfile.TemporaryDirectory(prefix="csvviz-code-") as workdir:
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(_CODE_RUNNER)],
                input=request,
                capture_output=True,
                timeout=_EXEC_TIMEOUT_SECONDS,
                cwd=workdir,
                env=_RUNNER_ENV,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {"error": "Code execution timed out"}
    if proc.returncode != 0 or len(proc.stdout) > _MAX_RUNNER_OUTPUT:
        return {"error": "Code execution failed"}
    try:
        envelope = json.loads(proc.stdout)
    except ValueError:
        return {"error": "Code execution failed"}
    return _decode_runner_result(envelope)


def _decode_runner_result(envelope):
    kind = envelope.get("kind") if isinstance(envelope, dict) else None
    if kind == "none":
        return {"result": None}
    if kind in ("scalar", "text"):
        return {"result": envelope.get("value")}
    if kind == "frame":
        return {"result": pd.DataFrame(envelope["rows"], columns=envelope["columns"])}
    if kind == "series":
        return {"result": pd.Series(envelope["values"], name=envelope.get("name"))}
    if kind == "error":
        return {"error": str(envelope.get("message", "Code execution failed"))}
    return {"error": "Code execution failed"}


def generate_narrative(df, insights, ollama_url, model):
    """Generate a plain-English narrative summary of the dataset."""
    desc = df.describe(include='all').to_string()
    shape = f"{len(df)} rows x {len(df.columns)} columns"
    cols = ", ".join(df.columns.tolist()[:30])
    insight_lines = "\n".join(
        f"- {i['title']}: {i['detail']}" for i in insights[:10]
    )

    prompt = f"""You are a data analyst writing a brief, insightful summary of a dataset.

Dataset: {shape}
Columns: {cols}

Statistics:
{desc}

Key findings:
{insight_lines}

Write a 3-5 paragraph narrative summary that:
1. Describes what this dataset appears to contain and its structure
2. Highlights the most interesting patterns, correlations, and anomalies
3. Notes any data quality issues (missing values, outliers, duplicates)
4. Suggests what questions this data could answer

Write in clear, professional English. Be specific with numbers. No markdown headers — just flowing paragraphs."""

    try:
        response = requests.post(
            f"{ollama_url}/api/chat",
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "think": False,
                "options": {"temperature": 0.3, "num_predict": 1024},
            },
            timeout=120,
        )
        response.raise_for_status()
        content = response.json().get("message", {}).get("content", "")
        return {"narrative": content.strip()}
    except requests.exceptions.ConnectionError:
        return {"narrative": None, "error": "Ollama not available"}
    except Exception as e:
        return {"narrative": None, "error": str(e)}


def check_ollama_health(ollama_url):
    """Check if Ollama is reachable."""
    try:
        r = requests.get(f"{ollama_url}/api/tags", timeout=5)
        r.raise_for_status()
        models = [m["name"] for m in r.json().get("models", [])]
        return {"available": True, "models": models}
    except Exception:
        return {"available": False, "models": []}
