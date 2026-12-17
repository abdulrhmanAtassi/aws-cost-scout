# aws-cost-scout

A CLI-based AWS cost optimization tool that analyzes OpenSearch, RDS, DynamoDB, Aurora, and DocumentDB usage — combining rule-based analysis with AI-powered recommendations to identify idle resources, detect over-provisioning, and generate detailed PDF reports.

---

## Installation

### Requirements

- Python 3.9+
- [pipx](https://pipx.pypa.io) (recommended for global CLI install)

### Install globally with pipx

pipx installs the tool in its own isolated environment so it doesn't touch your system Python packages.

```bash
# 1. Install pipx (if you don't have it)
brew install pipx

# 2. Add pipx's bin directory to your PATH (one-time setup)
pipx ensurepath

# 3. Reload your shell so the PATH change takes effect
source ~/.zshrc

# 4. Install aws-cost-scout
pipx install -e /path/to/aws-cost-scout

# 5. Verify
aws-cost-scout --help
```

> After step 3, every new terminal you open will have `aws-cost-scout` available automatically — you never need to run `source ~/.zshrc` again.

### Install in a local virtual environment (development)

```bash
# Clone the repo and enter the directory
git clone <repo-url>
cd aws-cost-scout

# Create and activate a venv
python3 -m venv .venv
source .venv/bin/activate

# Install in editable mode
pip install -e .

# Verify
aws-cost-scout --help
```

---

## Configuration

Copy `.env.example` to `.env` and fill in your values:

```bash
cp .env.example .env
```

Key variables:

| Variable | Description | Default |
|---|---|---|
| `AWS_PROFILE` | Named AWS profile from `~/.aws/credentials` | `default` |
| `AWS_REGION` | AWS region to scan | `us-east-1` |
| `OPENAI_API_KEY` | OpenAI API key for AI recommendations | — |
| `OPENAI_MODEL` | OpenAI model to use | `gpt-4o` |
| `BEDROCK_REGION` | Region where Amazon Bedrock is enabled | `us-east-1` |
| `LOG_LEVEL` | Logging verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`) | `INFO` |
| `OUTPUT_DIR` | Directory for generated reports | `./reports` |
| `COST_HISTORY_DAYS` | Days of cost history to analyse | `30` |

## PDF report

```bash
aws-cost-scout scan --mock --service rds --service aurora --service dynamodb --service documentdb --pdf report.pdf
aws-cost-scout scan --profile gp --service rds --service aurora -o report.json --pdf report.pdf
aws-cost-scout pdf report.json -o report.pdf      # from a saved JSON report
aws-cost-scout pdf report.json --summary          # without the per-finding evidence pages
```

The PDF is built from the same report dict as the terminal output and the JSON file
(`report/pdf_out.py`, reportlab): summary and savings by service, top savings,
commitments, one section per service with each finding's evidence, action and
constraints, warnings, alternatives / not evaluated, and the method and assumptions.

## AI layer (vector database + Bedrock)

```bash
aws-cost-scout ai index                                   # embed the AWS best-practice notes into Chroma (once)
aws-cost-scout ai search "idle rds instance" --service rds
aws-cost-scout scan --mock --service rds --service aurora --ai --pdf report.pdf          # Bedrock
aws-cost-scout scan --mock --service rds --service aurora --ai --ai-provider mock        # no model call
aws-cost-scout ai explain report.json --pdf report.pdf    # explain a saved report
```

How it works (RAG): each finding is turned into a short text, a local embedding model
(all-MiniLM-L6-v2) turns it into a vector, and Chroma returns the closest AWS best-practice
notes (`aws_cost_scout/ai/knowledge/best_practices.json`) and similar findings from earlier
scans. Amazon Bedrock (default model `amazon.nova-lite-v1:0`, set `BEDROCK_MODEL_ID` to change)
writes the explanation, priority and steps from that text only, as JSON. The answer is checked
(dollar amounts must come from the finding) and attached to the finding in the JSON report and
the PDF. The scan's findings are then saved as patterns for the next scans.

- Data stays in AWS: Bedrock uses your AWS profile / IAM role, no API key is stored.
  The profile needs `bedrock:InvokeModel`, and model access enabled in the Bedrock console.
- Local files: `~/.cache/aws-cost-scout/vectors` (Chroma) and `~/.cache/aws-cost-scout/ai_cache.json`
  (cached answers, so re-running costs nothing).
- Every scan saves its findings to the pattern history (`--no-history` to skip), so later scans can match against them. The rule engine's numbers are never changed by the AI layer.
