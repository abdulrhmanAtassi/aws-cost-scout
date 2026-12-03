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
