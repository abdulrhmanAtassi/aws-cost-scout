from setuptools import setup, find_packages

with open("README.md", "r", encoding="utf-8") as fh:
    long_description = fh.read() if __import__("os").path.exists("README.md") else ""

with open("requirements.txt", "r", encoding="utf-8") as fh:
    requirements = [
        line.strip()
        for line in fh
        if line.strip() and not line.startswith("#")
    ]

setup(
    name="aws-cost-scout",
    version="0.1.0",
    author="Abdulrhman Atassi",
    author_email="a.atassi2003@gmail.com",
    description="AI-Enhanced AWS Cost Optimization Platform",
    long_description=long_description,
    long_description_content_type="text/markdown",
    url="https://github.com/abdulrhmanatassi/aws-cost-scout",
    packages=find_packages(exclude=["tests*"]),
    package_data={"aws_cost_scout.ai": ["knowledge/*.json"]},
    include_package_data=True,
    python_requires=">=3.9",
    install_requires=requirements,
    entry_points={
        "console_scripts": [
            "aws-cost-scout=aws_cost_scout.cli:cli",
        ],
    },
    classifiers=[
        "Development Status :: 3 - Alpha",
        "Intended Audience :: Developers",
        "Intended Audience :: System Administrators",
        "Topic :: System :: Systems Administration",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3.9",
        "Programming Language :: Python :: 3.10",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
        "License :: OSI Approved :: MIT License",
        "Operating System :: OS Independent",
    ],
    keywords="aws cost optimization ai cloud",
)
