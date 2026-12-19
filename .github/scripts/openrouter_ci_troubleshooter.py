#!/usr/bin/env python3
"""Analyze failed GitHub Actions logs with OpenRouter; advice only, never edits code."""
import json, os, sys, urllib.request, urllib.error

key = os.environ.get("OPENROUTER_API_KEY")
if not key:
    print("OPENROUTER_API_KEY is not configured", file=sys.stderr); sys.exit(2)
context = {
    "repository": os.environ.get("GITHUB_REPOSITORY", ""),
    "workflow": os.environ.get("FAILED_WORKFLOW", ""),
    "run_id": os.environ.get("FAILED_RUN_ID", ""),
    "run_url": os.environ.get("FAILED_RUN_URL", ""),
    "branch": os.environ.get("FAILED_BRANCH", ""),
    "commit": os.environ.get("FAILED_SHA", ""),
    "failure_logs": sys.stdin.read()[-24000:],
}
prompt = (
 "You are a cautious CI troubleshooting engineer. Analyze this failed GitHub Actions run. "
 "Use only evidence in the metadata/logs; distinguish confirmed cause from hypotheses. "
 "Return: concise root cause, exact suggested fix(s), files likely involved, validation commands, "
 "and any secrets/security risks. Do not suggest exposing secrets or disabling tests/guards. "
 "You cannot edit the repository.\n\n"
 + json.dumps(context, ensure_ascii=False)
)
body = json.dumps({
 "model": os.environ.get("OPENROUTER_MODEL", "openrouter/auto"),
 "messages": [{"role":"user","content":prompt}],
 "temperature": 0.1,
 "max_tokens": 1200
}).encode()
req = urllib.request.Request(
 "https://openrouter.ai/api/v1/chat/completions", data=body,
 headers={"Authorization":"Bearer "+key, "Content-Type":"application/json",
          "HTTP-Referer":"https://github.com/"+context["repository"],
          "X-Title":"GitHub Actions Failure Troubleshooter"}, method="POST")
try:
 with urllib.request.urlopen(req, timeout=60) as response:
  result=json.loads(response.read())
 answer=result["choices"][0]["message"]["content"]
except (urllib.error.HTTPError, urllib.error.URLError, KeyError, ValueError) as exc:
 print("OpenRouter troubleshooting request failed: "+str(exc), file=sys.stderr); sys.exit(1)
summary=os.environ.get("GITHUB_STEP_SUMMARY")
if summary:
 with open(summary,"a",encoding="utf-8") as f:
  f.write("# OpenRouter CI failure analysis\n\n")
  f.write("**Workflow:** "+context["workflow"]+"  \n")
  f.write("**Run:** "+context["run_url"]+"\n\n")
  f.write(answer+"\n")
print(answer)
