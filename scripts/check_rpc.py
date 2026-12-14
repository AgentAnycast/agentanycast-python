"""Compare installed Python messages and client RPC bindings to a Buf descriptor set."""

import argparse
import hashlib
import importlib
import json
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from google.protobuf.descriptor_pb2 import FileDescriptorSet
from google.protobuf.symbol_database import Default

import agentanycast


def verify(path):
    sources = FileDescriptorSet.FromString(path.read_bytes())
    root = Path(agentanycast.__file__).parent / "_generated"
    expected = {f.name: f for f in sources.file if f.name.startswith("agentanycast/")}
    if not expected:
        raise ValueError("No AgentAnycast descriptors")
    for suffix in ("_pb2.py", "_pb2_grpc.py"):
        files = {
            p.relative_to(root).as_posix().removesuffix(suffix) + ".proto"
            for p in root.rglob("*" + suffix)
        }
        if files != expected.keys():
            raise ValueError(f"{suffix} file set differs: {sorted(files ^ expected.keys())}")
    checked = {}
    for name, source in expected.items():
        module = name.removesuffix(".proto").replace("/", ".")
        generated = importlib.import_module(module + "_pb2")
        if type(source).FromString(generated.DESCRIPTOR.serialized_pb) != source:
            raise ValueError(f"Descriptor mismatch: {name}")
        bindings = importlib.import_module(module + "_pb2_grpc")
        for service in source.service:
            full_name = f"{source.package}.{service.name}"
            # Exercise the actual stub constructor without connecting to a daemon.
            # Distinct call objects expose swapped RPC names, paths and stream modes.
            channel = Mock()
            for shape in ("unary_unary", "unary_stream", "stream_unary", "stream_stream"):
                getattr(channel, shape).side_effect = lambda route, _shape=shape, **kwargs: (
                    route,
                    _shape,
                    kwargs,
                )
            # Protobuf classes can share the same native serializer. Mark each
            # request type while constructing the stub to identify its binding.
            with ExitStack() as stack:
                for name_in in {method.input_type for method in service.method}:
                    cls = Default().GetSymbol(name_in.lstrip("."))
                    stack.enter_context(patch.object(cls, "SerializeToString", name_in))
                stub = getattr(bindings, service.name + "Stub")(channel)
            if set(vars(stub)) != {m.name for m in service.method}:
                raise ValueError(f"Method set differs: {full_name}")
            for method in service.method:
                route = f"/{full_name}/{method.name}"
                actual_route, shape, params = getattr(stub, method.name)
                wanted = "_".join(
                    "stream" if b else "unary"
                    for b in (method.client_streaming, method.server_streaming)
                )
                output = params["response_deserializer"](b"")
                if (
                    actual_route != route
                    or shape != wanted
                    or params["request_serializer"] != method.input_type
                    or "." + output.DESCRIPTOR.full_name != method.output_type
                ):
                    raise ValueError(f"Binding mismatch: {route}")
            checked[full_name] = len(service.method)
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    if (root / ".proto-hash").read_text().strip() != sha:
        raise ValueError("Installed SDK and selected RPC descriptor digests differ")
    return {"files": len(expected), "services": checked, "descriptorSha256": sha}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("descriptors", type=Path)
    print(json.dumps(verify(parser.parse_args().descriptors), sort_keys=True))
