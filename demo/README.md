# Hallmark notebooks

Start with the quick start. Each notebook below has its own setup and cleanup;
you do not need to run another notebook first. Run the cells from top to bottom.
The examples use small, synthetic text files, not scientific observations.

## Start here

| Notebook | What you will do |
| --- | --- |
| [1. Quick start](01_quickstart.ipynb) | Create a catalog, select files by their parameters, and save a version. |
| [2. Local versioning](02_local_versioning.ipynb) | Change a file, inspect and unstage changes, and switch between versions. |
| [3. Remote data](03_remote_data.ipynb) | Catalog a small archive, download a subset, and share the catalog. |

These three notebooks use Python. They need no external account or SSH server.
The remote notebook uses [demo_support.py](demo_support.py) to serve four sample
files on your own computer. The helper is only demo setup; the catalog and
download steps use Hallmark directly. Keep it beside the notebooks.

## Installation

Use Python 3.9 or newer and install Git. From this development checkout, run:

```sh
python -m pip install -e . jupyterlab ipykernel
python -m jupyterlab demo
```

Choose the Python kernel from that environment. These notebooks describe the
development branch; an older PyPI release may have a different API.
For a fresh run, restart the kernel and run all cells. The final cell removes
the temporary data created by that notebook.

## Further examples

| Notebook | Purpose |
| --- | --- |
| [Python reference](demo_python.ipynb) | A longer tour of local operations, ParaFrame selection, and SSH data access. |
| [Command-line reference](demo_cli.ipynb) | The corresponding `hm` commands; requires a Bash kernel. |
| [Adding and unstaging files](demo_add.ipynb) | Detailed cases, multiple filename formats, and format detection. |
| [Advanced remote data](demo_private_data.ipynb) | Authentication, multiple sources, mirrors, checksums, and caching. |

The Python and command-line reference notebooks need an accessible SSH server
for their remote sections. Follow their connection instructions; interactive
two-factor SSH authentication is not supported.

The advanced remote notebook starts local test servers. Its optional S3 example
also needs `boto3` and `moto[s3]`; it skips that example if they are not installed.
These longer notebooks are references for specific features, rather than the
starting point.
