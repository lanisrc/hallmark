Data backends
=============

A data backend discovers files and transfers them from a data source. It does
not determine where the Hallmark catalog is hosted. The same catalog can be
shared through GitHub, an HTTP server or SFTP while its backend accesses a
separate data service.

Built-in backends and configuration
-----------------------------------

``hallmark.remote.backends`` exposes the common ``DataBackend`` base and these
implementations:

* ``HttpBackend`` transfers HTTP(S) files and discovers supported HTML indexes.
* ``SshBackend`` uses SFTP for both SSH and SFTP data URLs, including accounts
  without a login shell.
* ``CyVerseBackend`` extends HTTP support with CyVerse directory and metadata
  parsing.
* ``WebDavBackend`` (``webdav``) lists collections with WebDAV ``PROPFIND``
  requests and transfers files over HTTP(S). It suits servers without a
  browsable index, such as Nextcloud, ownCloud and iRODS davrods, and records
  the checksums those servers keep (``oc:checksums``) as ``server`` checksums.
* ``S3Backend`` (``s3``) lists and transfers objects in AWS S3 and compatible
  stores for ``s3://BUCKET/PREFIX/`` remotes. It needs the optional ``boto3``
  dependency (``pip install hallmark[s3]``). Its backend options are
  ``endpoint_url`` (for stores other than AWS), ``region``,
  ``addressing_style`` (``auto``, ``virtual`` or ``path``), ``anonymous``
  (``true`` for public buckets), ``page_size`` (objects per listing request, at
  most 1000) and ``etag_md5`` (``auto`` treats single-part ETags as MD5
  checksums; leave it unset for buckets that encrypt objects with KMS or
  customer keys, whose ETags are not checksums). A download is compared with
  the full-object checksum S3 stores for the object, when it has one; an
  object stored without a checksum, or uploaded in parts with a checksum of
  its parts, is not checked this way. The check needs boto3 1.36 or later
  and, for CRC32C and CRC64NVME, the ``awscrt`` package; the ``s3`` extra
  installs both.

Without an explicit backend, Hallmark selects one from the data URL:
``ssh`` for SSH and SFTP URLs, ``s3`` for S3 URLs, ``webdav`` for ``webdav://`` and ``webdavs://``
URLs (stored as ``http://`` and ``https://``) and for signed-in CyVerse
``/dav/`` URLs, ``cyverse`` for other CyVerse URLs, and ``http`` otherwise.
Explicit selection takes precedence. For example:

.. code-block:: bash

   hm init ./observations
   cd ./observations
   hm add 'https://data.example.org/export/' \
       --backend http --filter '**/*.fits'
   hm commit -m "Record remote catalog"

For an installed plugin, pass its registered name and an optional YAML mapping:

.. code-block:: bash

   hm init ./survey
   cd ./survey
   hm add 'https://survey.example.org/release/' \
       --backend survey --backend-options ./survey-options.yml
   hm commit -m "Record remote catalog"

``repo.add(url, backend="survey", backend_options=options)``
accepts the same settings in Python. The data remote stores ``backend`` and
``backend_options`` alongside its ``name``, ``url`` and optional ``auth``:

.. code-block:: yaml

   remote:
     - name: origin
       url: https://survey.example.org/release/
       backend: survey
       backend_options:
         release: dr1

Options contain ordinary configuration that can be shared with the catalog.
Keep tokens, passwords and private keys outside them. The built-in backends
take credentials from local auth profiles; without one, HTTP retains Requests'
authentication and environment behavior. A plugin documents how it obtains any
additional credentials locally.
The example ``release`` option above is interpreted by the plugin, not Hallmark.

Update an existing remote in Python with
``repo.set_config(remote_backend="survey", remote_backend_options=options)``.
Passing ``remote_backend=""`` returns to URL-based selection; passing
``remote_backend_options={}`` clears the options. ``None`` leaves the respective
setting unchanged, with one exception: a new ``remote_url`` replaces a stored
backend that was the automatic choice for the old URL with the automatic choice
for the new one, while a backend chosen by hand is kept.
Configurations without backend fields remain valid.

``repo.plan_download()`` reads the local catalog without opening a connection.
The plan captures its selected backend name and deeply immutable options, in
addition to its source URL, profile reference, destination and file metadata.
Changes to repository settings or the caller's original options mapping do not
redirect an approved plan. Install or register the selected plugin before
executing a transfer that uses it.

Writing a backend
-----------------

Implement ``DataBackend`` or extend an existing backend. All classes receive
an ``OperationContext`` through ``__init__(context)``. The context exposes the
validated ``RemoteSpec`` as ``context.remote`` and its frozen options as
``context.remote.backend_options``. ``context.session()`` supplies a Requests
session per worker thread; ``context.check_cancelled()`` raises when the
operation has been cancelled.

.. list-table:: Backend contract
   :header-rows: 1
   :widths: 35 65

   * - Method
     - Responsibility
   * - ``prepare()``
     - Check access and prepare operation resources before discovery or transfer.
       Repeated calls must be safe.
   * - ``iter_entries(on_directory=None)``
     - Yield ``RemoteEntry`` records with literal logical paths relative to the
       dataset root. Report completed directories through the optional callback.
       Missing sizes, timestamps and published checksums remain ``None``.
       Set ``checksum_source="server"`` on a digest the service itself reports;
       the catalog records it so collaborators can tell it from a published
       checksum file (``"published"``).
   * - ``read_text(relative_path, limit)``
     - Read metadata within the supplied byte limit and return decoded text.
       Reject oversized responses and propagate access or connection errors.
   * - ``fetch(relative_path, destination, *, chunk_size=8192)``
     - Write a payload to the caller-managed temporary path. Check cancellation
       during transfer and call ``context.on_bytes(count)`` when set.
   * - ``cancel()``
     - Stop resources started by this backend, including active child operations.
   * - ``close()``
     - Release connections and processes when the operation ends.

Raise
``CapabilityError`` when a backend cannot list or read metadata, and
``RemoteObjectMissing`` for an absent metadata object. These exceptions are
available from ``hallmark.remote.backends``. Do not disguise authentication failures
as missing objects.

Backends that use local credentials declare ``auth_type = "http"`` (or
``"s3"``); the operation context then provides the remote's profile as
``context.auth``. Subclasses of ``HttpBackend`` inherit HTTP profile support.

Discovery reads listings and published metadata only. It must not download
payloads to infer checksums. The shared downloader owns approval, destination
path validation, checksum verification, atomic replacement and worker
concurrency. Backends map logical paths to server paths or API requests and
write only to the temporary destination they are given.

An instance can serve concurrent ``fetch`` calls. Protect shared mutable
state, use thread-local sessions, and check cancellation in listing, metadata
and transfer loops. Document any server concurrency limit. ``cancel`` may run
while workers are active; make it and ``close`` safe to call during cleanup.
Keep resource acquisition in ``prepare`` or managed contexts so partial setup
can be cleaned up after failures.

For example, an HTTP service can publish a small ``manifest.json`` array with
``path``, optional ``size`` and optional ``sha256`` fields. Save this adapter as
``my_survey/backend.py`` in an installable Python package:

.. code-block:: python

   import json

   from hallmark.remote.backends import HttpBackend, RemoteEntry


   class SurveyBackend(HttpBackend):
       """Read a published manifest; inherit bounded HTTP reads and transfers."""

       def iter_entries(self, on_directory=None):
           records = json.loads(self.read_text("manifest.json", self.context.text_limit))
           for record in records:
               self.context.check_cancelled()
               digest = record.get("sha256")
               yield RemoteEntry(
                   path=record["path"],
                   size=record.get("size"),
                   checksum_algorithm="sha256" if digest else None,
                   checksum=digest,
                   checksum_source="server" if digest else None,
               )
           if on_directory is not None:
               on_directory("")

Register the class for the current Python process before remote discovery or
transfer:

.. code-block:: python

   from hallmark import Repo, register_backend
   from my_survey.backend import SurveyBackend

   register_backend("survey", SurveyBackend)
   repo = Repo.init("survey")
   repo.add(
       "https://survey.example.org/release/",
       backend="survey",
   )
   repo.commit("Record remote catalog")

For CLI use and other collaborators, publish the class as an entry point in
the plugin package's ``pyproject.toml``:

.. code-block:: toml

   [project.entry-points."hallmark.backends"]
   survey = "my_survey.backend:SurveyBackend"

Install that package in the same Python environment as Hallmark. Entry points
and ``register_backend`` use the same registry; duplicate names and classes
that do not subclass ``DataBackend`` are rejected. Register through one route
per process. Repository configuration stores registered names, never arbitrary
Python import paths. Old ``hallmark.transport`` imports remain supported as
compatibility aliases.
