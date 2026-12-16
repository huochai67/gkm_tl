"""Dynamic Master messages from the bundled Master protobuf descriptor (3.7.1).

Schemas follow the ``client.master`` / ``client.common`` / ``client.enums``
definitions bundled in this directory.

Regenerate from the repository root (no Python code generation required):
    protoc -I lib/proto/master --include_imports \
        --descriptor_set_out=lib/proto/master/master.desc \
        lib/proto/master/client/master/*.proto

The pool is private, so Master API descriptors can coexist with these schemas.
"""

from functools import lru_cache
from pathlib import Path

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory


@lru_cache(maxsize=1)
def _pool():
    descriptors = descriptor_pb2.FileDescriptorSet.FromString(
        Path(__file__).with_name("master.desc").read_bytes()
    )
    pool = descriptor_pool.DescriptorPool()
    # protoc --include_imports emits dependencies before their dependants.
    for descriptor in descriptors.file:
        pool.Add(descriptor)
    return pool


@lru_cache(maxsize=None)
def master_message(table: str):
    """Return a table's message class, failing on an unsupported Master table."""
    try:
        descriptor = _pool().FindMessageTypeByName(f"client.master.{table}")
    except KeyError:
        raise ValueError(f"Unknown Master table schema: {table!r}; update bundled schemas") from None
    return message_factory.GetMessageClass(descriptor)
