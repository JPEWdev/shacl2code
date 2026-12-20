#
# Copyright (c) 2024 Joshua Watt
#
# SPDX-License-Identifier: MIT

import ast
import collections.abc
import hashlib
import importlib
import json
import os
import re
import subprocess
import sys
import textwrap
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jsonschema

import pyshacl

import pytest

import rdflib

from shacl2code.lang.python import (
    SHACLOBJECT_RESERVED_WORDS,
    is_effectively_extensible,
)
from shacl2code.model import Class

from testfixtures import jsonvalidation, timetests

THIS_FILE = Path(__file__)
THIS_DIR = THIS_FILE.parent
TOP_DIR = THIS_DIR.parent

DATA_DIR = THIS_DIR / "data"

TEST_MODEL = THIS_DIR / "data" / "model" / "test.ttl"

TEST_CONTEXT = THIS_DIR / "data" / "model" / "test-context.json"

SPDX3_CONTEXT_URL = "https://spdx.github.io/spdx-3-model/context.json"

TEST_TZ = timezone(timedelta(hours=-2), name="TST")

MODEL_VERSION = "1.0.0.alpha"

VALIDATION_ERROR = object()

ENCODE_ERROR = object()


def shacl2code_generate(args, python_args, outfile):
    p = subprocess.run(
        [
            "shacl2code",
            "generate",
        ]
        + args
        + ["python"]
        + python_args
        + [
            "--output",
            outfile,
        ],
        check=True,
        stdout=subprocess.PIPE,
        encoding="utf-8",
    )

    # Add a py.typed file for type checking
    (outfile / "py.typed").touch()
    return p


def run_stubtest(tmp_path, module_name):
    """Run stubtest on the generated package tmp_path/module_name."""
    pythonpath = os.environ.get("PYTHONPATH")
    if pythonpath:
        pythonpath = os.pathsep.join([str(tmp_path), pythonpath])
    else:
        pythonpath = str(tmp_path)

    env = os.environ.copy()
    env["PYTHONPATH"] = pythonpath

    # No --ignore-missing-stub: a new public symbol must get a stub.
    # No --ignore-unused-allowlist: a stale allowlist entry must be
    # removed instead of silently hiding whatever it matches next.
    subprocess.run(
        [
            "stubtest",
            module_name,
            "--allow",
            DATA_DIR / "stubtest" / "allow.txt",
        ],
        encoding="utf-8",
        check=True,
        env=env,
    )


@pytest.fixture(scope="module")
def python_model(tmp_path_factory, test_context_url):
    tmp_directory = tmp_path_factory.mktemp("pythontestcontext")
    module_name = "pymodel"
    output_dir = tmp_directory / module_name
    shacl2code_generate(
        [
            "--input",
            TEST_MODEL,
            "--context",
            test_context_url,
            "--jss-signature",
            "signatures",
        ],
        [
            "--version",
            MODEL_VERSION,
        ],
        output_dir,
    )
    yield tmp_directory, module_name


@pytest.fixture
def python_model_env(python_model):
    module_path, module_name = python_model
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        env.get("PYTHONPATH", "").split(os.pathsep) + [str(module_path)]
    )
    return env, module_name


@pytest.fixture(scope="module")
def model_script(tmp_path_factory, python_model):
    tmp_directory = tmp_path_factory.mktemp("pythonmodelscript")
    module_path, module_name = python_model

    script = tmp_directory / "script.py"
    script.write_text(textwrap.dedent(f"""\
        #! /usr/bin/env python3
        import sys
        sys.path.append("{module_path}")

        import {module_name}

        sys.exit({module_name}.main())
        """))
    script.chmod(0o755)
    yield script


@pytest.fixture(scope="function")
def model(python_model):
    module_path, module_name = python_model

    old_path = sys.path[:]
    sys.path.append(str(module_path))
    try:
        # Reload all model modules
        for m in list(sys.modules):
            if m == module_name or m.startswith(module_name + "."):
                importlib.reload(sys.modules[m])
        yield importlib.import_module(module_name)
    finally:
        sys.path = old_path


MODEL_TESTS = (
    "args,python_args",
    [
        pytest.param(
            ["--input", TEST_MODEL],
            [],
            id="Model",
        ),
        pytest.param(
            ["--input", TEST_MODEL, "--context-url", TEST_CONTEXT, SPDX3_CONTEXT_URL],
            [],
            id="Context URL",
        ),
        pytest.param(
            ["--input", TEST_MODEL],
            ["--include-main=no"],
            id="No main",
        ),
        pytest.param(["--input", TEST_MODEL], ["--version=1.0.0"], id="Version"),
        pytest.param(
            ["--input", TEST_MODEL, "--jss-signature", "signatures"],
            [],
            id="JSS Signature",
        ),
    ],
)


@pytest.mark.parametrize(*MODEL_TESTS)
class TestOutput:
    """
    Test syntax and formatting of the output file
    """

    def test_output_syntax(self, model_script, args, python_args):
        """
        Checks that the output file is valid python syntax by executing it"
        """
        subprocess.run([model_script, "--help"], check=True)

    def test_trailing_whitespace(self, tmp_path, args, python_args):
        """
        Tests that the generated file does not have trailing whitespace
        """
        output_dir = tmp_path / "output"
        shacl2code_generate(args, python_args, output_dir)

        for p in output_dir.iterdir():
            for num, line in enumerate(p.read_text().splitlines()):
                assert (
                    re.search(r"\s+$", line) is None
                ), f"{p}: Line {num + 1} has trailing whitespace"

    def test_tabs(self, tmp_path, args, python_args):
        """
        Tests that the output file doesn't contain tabs
        """
        output_dir = tmp_path / "output"
        shacl2code_generate(args, python_args, output_dir)

        for p in output_dir.iterdir():
            for num, line in enumerate(p.read_text().splitlines()):
                assert "\t" not in line, f"{p}: Line {num + 1} has tabs"


@pytest.mark.parametrize(*MODEL_TESTS)
class TestCheckType:
    """
    Static type checking tests for the generated Python code
    """

    def test_mypy(self, tmp_path, args, python_args):
        """
        Mypy static type checking
        """
        output_dir = tmp_path / "pymodel"
        shacl2code_generate(args, python_args, output_dir)
        subprocess.run(
            ["mypy", output_dir],
            encoding="utf-8",
            check=True,
        )
        # Run again on just the .py files
        subprocess.run(
            ["mypy"] + [f for f in output_dir.iterdir() if f.suffix == ".py"],
            encoding="utf-8",
            check=True,
        )

    def test_stubtest(self, tmp_path, args, python_args):
        """
        Mypy stub checks to ensure pyi stubs are in sync with py code
        """
        output_dir = tmp_path / "pymodel"
        shacl2code_generate(args, python_args, output_dir)
        run_stubtest(tmp_path, "pymodel")

    def test_pyrefly(self, tmp_path, args, python_args):
        """
        Pyrefly static type checking
        """
        output_dir = tmp_path / "pymodel"
        shacl2code_generate(args, python_args, output_dir)
        subprocess.run(
            ["pyrefly", "check", "-p", "default", "--search-path", tmp_path]
            + list(output_dir.iterdir()),
            encoding="utf-8",
            check=True,
        )

    def test_pyright(self, tmp_path, args, python_args):
        """
        Pyright static type checking
        """
        output_dir = tmp_path / "pymodel"
        shacl2code_generate(args, python_args, output_dir)
        subprocess.run(
            ["pyright"] + list(output_dir.iterdir()),
            encoding="utf-8",
            check=True,
        )

    def test_flake8(self, tmp_path, args, python_args):
        """
        Flake8 linting
        """
        output_dir = tmp_path / "pymodel"
        shacl2code_generate(args, python_args, output_dir)
        subprocess.run(
            ["flake8", "--config", TOP_DIR / ".flake8"] + list(output_dir.iterdir()),
            encoding="utf-8",
            check=True,
        )

    def test_bandit(self, tmp_path, args, python_args):
        """
        Bandit security linting
        """
        output_dir = tmp_path / "pymodel"
        shacl2code_generate(args, python_args, output_dir)
        subprocess.run(
            ["bandit", "-r", output_dir],
            encoding="utf-8",
            check=True,
        )


EXTENSIBLE_DERIVED_MODEL = DATA_DIR / "extensible-derived.ttl"


def test_stubtest_extensible_derived(tmp_path):
    """A subclass of an extensible class accepts typ in its stub, as at runtime."""
    output_dir = tmp_path / "extdrvmodel"
    shacl2code_generate(["--input", EXTENSIBLE_DERIVED_MODEL], [], output_dir)
    run_stubtest(tmp_path, "extdrvmodel")


def _class(_id, parent_ids=(), is_extensible=False):
    return Class(
        _id=_id,
        clsname=[_id],
        parent_ids=list(parent_ids),
        derived_ids=[],
        properties=[],
        is_extensible=is_extensible,
    )


def test_is_effectively_extensible():
    """Extensible if the class or any ancestor, through any parent, is."""
    base = _class("base", is_extensible=True)
    mid = _class("mid", parent_ids=["base"])
    leaf = _class("leaf", parent_ids=["mid"])
    unrelated = _class("unrelated")
    second = _class("second", parent_ids=["unrelated", "base"])
    classes = {
        "base": base,
        "mid": mid,
        "leaf": leaf,
        "unrelated": unrelated,
        "second": second,
    }

    assert is_effectively_extensible(base, classes)
    assert is_effectively_extensible(mid, classes)
    assert is_effectively_extensible(leaf, classes)
    assert is_effectively_extensible(second, classes)
    assert not is_effectively_extensible(unrelated, classes)


@pytest.fixture
def python_usage_script(python_model_env, tmp_path):
    env, module_name = python_model_env

    script_path = tmp_path / "script.py"
    script_path.write_text(textwrap.dedent(f"""
            #! /usr/bin/env python3
            from typing import ClassVar, Iterable, List, MutableSequence, Sequence, Union
            import {module_name}

            print({module_name}.enumType.foo)

            class OERecipeExtension({module_name}.extensible_abstract_class):
                TYPE: ClassVar[str] = "http://example.org/shacl2code-test/recipe-extension"
                NODE_KIND: ClassVar[{module_name}.NodeKind] = {module_name}.NodeKind.BlankNodeOrIRI
                PROPERTIES: ClassVar[List[{module_name}.ClassProp]] = [
                    {module_name}.ClassProp(
                        "is_native",
                        lambda: {module_name}.BooleanProp(),
                        iri="http://example.org/shacl2code-test/is-native",
                        max_count=1,
                    ),
                ]

            def test1(o: {module_name}.link_class) -> int:
                return len(o.link_class_link_list_prop)

            def test2(o: {module_name}.link_class) -> Iterable[Union[{module_name}.link_class, str]]:
                yield from o.link_class_link_list_prop

            def test3(a: {module_name}.link_class, b: {module_name}.link_class) -> bool:
                return a in b.link_class_link_list_prop

            def test4(lst: Iterable[{module_name}.SHACLObject]) -> List[{module_name}.SHACLObject]:
                return sorted(lst)

            def take_seq(s: Sequence[str]) -> int:
                return len(s)

            def take_mutseq(s: MutableSequence[str]) -> None:
                s.append("x")

            def test5(o: {module_name}.test_class) -> int:
                take_mutseq(o.test_class_string_list_prop)
                return take_seq(o.test_class_string_list_prop)
            """))

    # Validate the script runs
    subprocess.run([sys.executable, script_path], env=env, check=True)
    yield env, script_path


class TestUsageType:
    def test_mypy(self, python_usage_script):
        env, script_path = python_usage_script
        subprocess.run(
            ["mypy", script_path],
            encoding="utf-8",
            env=env,
            check=True,
        )

    def test_pyright(self, python_usage_script):
        env, script_path = python_usage_script
        subprocess.run(
            ["pyright", script_path],
            encoding="utf-8",
            env=env,
            check=True,
        )

    def test_pyrefly(self, python_usage_script):
        env, script_path = python_usage_script
        subprocess.run(
            ["pyrefly", "check", "-p", "default", script_path],
            encoding="utf-8",
            env=env,
            check=True,
        )


@pytest.mark.parametrize(
    "mistake",
    [
        pytest.param("o.link_class_link_list_prp", id="instance-attr"),
        pytest.param("{module}.link_clas", id="module-attr"),
        pytest.param("o.link_class_tag = None", id="set-none"),
        pytest.param("{module}.link_class(link_class_tag=None)", id="init-none"),
    ],
)
@pytest.mark.parametrize(
    "checker",
    [
        pytest.param(["mypy"], id="mypy"),
        pytest.param(["pyright"], id="pyright"),
        pytest.param(["pyrefly", "check", "-p", "default"], id="pyrefly"),
    ],
)
def test_usage_type_error(python_model_env, tmp_path, checker, mistake):
    """
    Misuse of a generated class or module is reported by each type checker
    """
    env, module_name = python_model_env

    script_path = tmp_path / "script.py"
    script_path.write_text(
        "import {m}\n\n\ndef f(o: {m}.link_class) -> None:\n    {x}\n".format(
            m=module_name, x=mistake.format(module=module_name)
        )
    )

    p = subprocess.run(
        checker + [str(script_path)],
        encoding="utf-8",
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    assert p.returncode != 0, p.stdout
    assert re.search(r"script\.py:5\b", p.stdout), p.stdout


@pytest.mark.parametrize(
    "checker",
    [
        pytest.param(["mypy"], id="mypy"),
        pytest.param(["pyright"], id="pyright"),
        pytest.param(["pyrefly", "check", "-p", "default"], id="pyrefly"),
    ],
)
def test_usage_property_access(python_model_env, tmp_path, checker):
    """
    Reading, setting and deleting properties passes each type checker
    """
    env, module_name = python_model_env

    script_path = tmp_path / "script.py"
    script_path.write_text(
        "from typing import Optional\n"
        f"from {module_name} import link_class\n\n\n"
        "def f(o: link_class) -> None:\n"
        "    o.link_class_tag = 'a'\n"
        "    t: Optional[str] = o.link_class_tag\n"
        "    del o.link_class_tag\n"
        "    o.link_class_link_list_prop = [o]\n"
        "    del o.link_class_link_list_prop\n"
        "    link_class(link_class_tag='a', link_class_link_list_prop=[o])\n"
    )

    p = subprocess.run(
        checker + [str(script_path)],
        encoding="utf-8",
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    assert p.returncode == 0, p.stdout


def check_file(p, expect, digest):
    sha1 = hashlib.sha1()
    with p.open("rb") as f:
        while True:
            d = f.read(4096)
            if not d:
                break
            sha1.update(d)

    assert sha1.hexdigest() == digest

    with p.open("r") as f:
        data = json.load(f)

    assert data == expect


def test_roundtrip(model, tmp_path, roundtrip):
    doc = model.SHACLObjectSet()
    with roundtrip.open("r") as f:
        d = model.JSONLDDeserializer()
        d.read(f, doc)

    with roundtrip.open("r") as f:
        expect_data = json.load(f)

    outfile = tmp_path / "out.json"
    with outfile.open("wb") as f:
        s = model.JSONLDSerializer()
        digest = s.write(doc, f, indent=4)

    check_file(outfile, expect_data, digest)

    with outfile.open("wb") as f:
        s = model.JSONLDInlineSerializer()
        digest = s.write(doc, f)

    check_file(outfile, expect_data, digest)


def test_script_roundtrip(model_script, tmp_path, roundtrip):
    outpath = tmp_path / "out.json"

    subprocess.run(
        [model_script, roundtrip, "--outfile", outpath],
        check=True,
    )

    with roundtrip.open("r") as f:
        expect_data = json.load(f)

    with outpath.open("r") as f:
        data = json.load(f)

    assert data == expect_data


def test_module_roundtrip(python_model_env, tmp_path, roundtrip):
    env, module_name = python_model_env

    outpath = tmp_path / "out.json"
    subprocess.run(
        [sys.executable, "-m", module_name, roundtrip, "--outfile", outpath],
        check=True,
        env=env,
    )

    with roundtrip.open("r") as f:
        expect_data = json.load(f)

    with outpath.open("r") as f:
        data = json.load(f)

    assert data == expect_data


def test_from_rdf_roundtrip(model, tmp_path, roundtrip):
    with roundtrip.open("r") as f:
        expect_data = json.load(f)

    # Parse data using RDF
    g = rdflib.Graph()
    g.parse(roundtrip)

    # Convert to SHACL objects
    objset = model.SHACLObjectSet()
    model.RDFDeserializer().read(g, objset)

    # Copy context from expected roundtrip file (RDF doesn't preserve context)
    model.decode_context(model.JSONLDDecoder(expect_data["@context"]), objset)

    # Write out
    outfile = tmp_path / "out.json"
    with outfile.open("wb") as f:
        digest = model.JSONLDInlineSerializer().write(objset, f)

    check_file(outfile, expect_data, digest)


def test_to_rdf_roundtrip(model, tmp_path, roundtrip):
    with roundtrip.open("r") as f:
        expect_data = json.load(f)

    # Read JSON data
    objset = model.SHACLObjectSet()
    with roundtrip.open("r") as f:
        model.JSONLDDeserializer().read(f, objset)

    # Convert to RDF
    g = rdflib.Graph()
    model.RDFSerializer().write(objset, g)

    # Convert from RDF to new object set
    objset = model.SHACLObjectSet()
    model.RDFDeserializer().read(g, objset)

    # Copy context from expected roundtrip file (RDF doesn't preserve context)
    model.decode_context(model.JSONLDDecoder(expect_data["@context"]), objset)

    # Write out
    outfile = tmp_path / "out.json"
    with outfile.open("wb") as f:
        digest = model.JSONLDInlineSerializer().write(objset, f)

    check_file(outfile, expect_data, digest)


def test_jsonschema_validation(roundtrip, test_jsonschema):
    with roundtrip.open("r") as f:
        data = json.load(f)

    jsonschema.validate(data, schema=test_jsonschema)


@jsonvalidation.validation_tests()
def test_json_validation(passes, data, tmp_path, test_context_url, model_script):
    jsonvalidation.replace_context(data, test_context_url)

    data_file = tmp_path / "data.json"
    data_file.write_text(json.dumps(data))

    p = subprocess.run([model_script, data_file, "--outfile", os.devnull], check=False)
    if passes:
        assert p.returncode == 0
    else:
        assert p.returncode != 0


@jsonvalidation.link_tests()
def test_links(filename, name, expect_tag, model, tmp_path, test_context_url):
    data_file = tmp_path / "data.json"
    data_file.write_text(
        filename.read_text().replace("@CONTEXT_URL@", test_context_url)
    )

    objset = model.SHACLObjectSet()
    with data_file.open("r") as f:
        deserializer = model.JSONLDDeserializer()
        deserializer.read(f, objset)

    c = objset.find_by_id(name)
    assert isinstance(c, model.link_class)

    for o in objset.foreach_type(model.link_class):
        if o.link_class_tag == expect_tag:
            link = o
            break
    else:
        assert False, f"Unable to find object with tag '{expect_tag}'"

    assert c.link_class_link_prop is link
    assert c.link_class_link_prop_no_class is link
    assert c.link_class_link_list_prop == [link, link]


@pytest.mark.parametrize(
    "filename,expect,match",
    [
        pytest.param(
            "bad-object-type-inline.json",
            VALIDATION_ERROR,
            "Type test-class is not valid where",
            id="Bad object type for property (inline)",
        ),
        pytest.param(
            "bad-object-type-ref-before.json",
            VALIDATION_ERROR,
            "Value must be one of type: link_class, str. Got test_class",
            id="Bad object type for property (linked by ID before)",
        ),
        pytest.param(
            "bad-object-type-ref-after.json",
            VALIDATION_ERROR,
            "Value must be one of type: link_class, str. Got test_class",
            id="Bad object type for property (linked by ID after)",
        ),
    ],
)
def test_deserialize(filename, expect, match, model, test_context_url):
    objset = model.SHACLObjectSet()
    deserializer = model.JSONLDDeserializer()
    with (DATA_DIR / "python" / filename).open("r") as f:
        d = json.loads(f.read().replace("@CONTEXT_URL@", test_context_url))

    if expect is VALIDATION_ERROR:
        expect = model.ValidationError

    if issubclass(expect, Exception):
        with pytest.raises(expect, match=match):
            deserializer.deserialize_data(d, objset)
    else:
        deserializer.deserialize_data(d, objset)


def test_node_kind_blank(model, test_context_url):
    s = model.JSONLDSerializer()
    c1 = model.link_class()
    c2 = model.link_class()

    c1._id = "http://example.com/c1"
    c2._id = "http://example.com/c2"

    ref = model.node_kind_blank()

    with pytest.raises(model.ValidationError):
        ref._id = "http://example.com/name"

    # Blank node assignment is fine but not preserved when serializing
    ref._id = "_:blank"

    # No blank ID is written out for one reference (inline)
    c1.link_class_link_prop = ref
    result = s.serialize_data(model.SHACLObjectSet([c1, c2]))
    assert result == {
        "@context": test_context_url,
        "@graph": [
            {
                "@type": "link-class",
                "@id": "http://example.com/c1",
                "link-class-link-prop": {
                    "@type": "node-kind-blank",
                },
            },
            {
                "@type": "link-class",
                "@id": "http://example.com/c2",
            },
        ],
    }

    # Blank node is written out for multiple references
    c2.link_class_link_prop = ref
    result = s.serialize_data(model.SHACLObjectSet([c1, c2]))
    assert result == {
        "@context": test_context_url,
        "@graph": [
            {
                "@type": "node-kind-blank",
                "@id": "_:node_kind_blank0",
            },
            {
                "@type": "link-class",
                "@id": "http://example.com/c1",
                "link-class-link-prop": "_:node_kind_blank0",
            },
            {
                "@type": "link-class",
                "@id": "http://example.com/c2",
                "link-class-link-prop": "_:node_kind_blank0",
            },
        ],
    }

    # Listing in the root graph requires a blank node be written
    result = s.serialize_data(model.SHACLObjectSet([c1, ref]))
    assert result == {
        "@context": test_context_url,
        "@graph": [
            {
                "@type": "node-kind-blank",
                "@id": "_:node_kind_blank0",
            },
            {
                "@type": "link-class",
                "@id": "http://example.com/c1",
                "link-class-link-prop": "_:node_kind_blank0",
            },
        ],
    }


@pytest.mark.parametrize(
    "cls",
    ["node_kind_iri", "derived_node_kind_iri"],
)
def test_node_kind_iri(model, test_context_url, cls):
    TEST_ID = "http://serialize.example.com/name"
    TYP = cls.replace("_", "-")

    s = model.JSONLDSerializer()
    c1 = model.link_class()
    c2 = model.link_class()

    c1._id = "http://example.com/c1"
    c2._id = "http://example.com/c2"

    ref = getattr(model, cls)()

    with pytest.raises(model.ValidationError):
        ref._id = "_:blank"

    # serializing without an ID is not allowed
    with pytest.raises(model.EncodeError):
        s.serialize_data(model.SHACLObjectSet([ref]))

    # Inlining not allowed
    ref._id = TEST_ID

    c1.link_class_link_prop = ref
    result = s.serialize_data(model.SHACLObjectSet([c1, c2]))
    assert result == {
        "@context": test_context_url,
        "@graph": [
            {
                "@type": "link-class",
                "@id": "http://example.com/c1",
                "link-class-link-prop": TEST_ID,
            },
            {
                "@type": "link-class",
                "@id": "http://example.com/c2",
            },
            {
                "@type": TYP,
                "@id": TEST_ID,
            },
        ],
    }

    # Multiple references
    c2.link_class_link_prop = ref
    result = s.serialize_data(model.SHACLObjectSet([c1, c2]))
    assert result == {
        "@context": test_context_url,
        "@graph": [
            {
                "@type": "link-class",
                "@id": "http://example.com/c1",
                "link-class-link-prop": TEST_ID,
            },
            {
                "@type": "link-class",
                "@id": "http://example.com/c2",
                "link-class-link-prop": TEST_ID,
            },
            {
                "@type": TYP,
                "@id": TEST_ID,
            },
        ],
    }

    # Listing in the root graph forces reference
    result = s.serialize_data(model.SHACLObjectSet([c1, ref]))
    assert result == {
        "@context": test_context_url,
        "@graph": [
            {
                "@type": "link-class",
                "@id": "http://example.com/c1",
                "link-class-link-prop": TEST_ID,
            },
            {
                "@type": TYP,
                "@id": TEST_ID,
            },
        ],
    }


@pytest.mark.parametrize(
    "cls",
    ["id_prop_class", "inherited_id_prop_class"],
)
def test_id_name(model, test_context_url, cls):
    """
    Test that alternate ID property names work correctly,
    including serialization and initialization.
    """

    s = model.JSONLDSerializer()
    c = getattr(model, cls)()

    TEST_ID = "http://serialize.example.com/name"

    # Assign alternate ID
    c.testid = TEST_ID
    assert c.testid == TEST_ID

    # alternate ID is an alias for the _id property
    assert c._id == TEST_ID

    # Delete id
    del c.testid
    assert c.testid is None
    assert c._id is None

    # Serialization should use the alias name
    c._id = TEST_ID
    result = s.serialize_data(model.SHACLObjectSet([c]))
    assert result == {
        "@context": test_context_url,
        "@type": cls.replace("_", "-"),
        "testid": TEST_ID,
    }

    # Test initialization using ID alias
    c2 = getattr(model, cls)(testid=TEST_ID)
    assert c2.get_id() == TEST_ID
    assert c2.testid == TEST_ID


def test_get_id_none(model):
    """get_id returns None when no ID is set."""
    c = model.test_class()
    assert c.get_id() is None


def test_get_id_set(model):
    """get_id returns the assigned IRI."""
    c = model.test_class()
    c._id = "http://example.com/obj"
    assert c.get_id() == "http://example.com/obj"


def test_set_id(model):
    """set_id assigns the IRI."""
    c = model.test_class()
    c.set_id("http://example.com/obj")
    assert c._id == "http://example.com/obj"
    assert c.get_id() == "http://example.com/obj"


def test_set_id_none(model):
    """set_id(None) clears the ID."""
    c = model.test_class()
    c.set_id("http://example.com/obj")
    c.set_id(None)
    assert c.get_id() is None
    assert c._id is None


def test_set_id_roundtrip(model, test_context_url):
    """Object serialized with set_id value encodes correct @id."""
    s = model.JSONLDSerializer()
    c = model.test_class()
    c.set_id("http://example.com/set-id-obj")
    result = s.serialize_data(model.SHACLObjectSet([c]))
    assert result["@id"] == "http://example.com/set-id-obj"


@pytest.mark.parametrize("cls", ["id_prop_class", "inherited_id_prop_class"])
def test_get_id_with_alias(model, cls):
    """get_id returns ID set via alias property."""
    # id-prop-class is a class with an ID alias "testid"
    c = getattr(model, cls)()
    c.testid = "http://example.com/alias-obj"
    assert c.get_id() == "http://example.com/alias-obj"


@pytest.mark.parametrize("cls", ["id_prop_class", "inherited_id_prop_class"])
def test_set_id_with_alias(model, cls):
    """set_id makes ID accessible through alias property."""
    # id-prop-class is a class with an ID alias "testid"
    c = getattr(model, cls)()
    c.set_id("http://example.com/alias-obj")
    assert c.testid == "http://example.com/alias-obj"
    assert c.get_id() == "http://example.com/alias-obj"


SAME_AS_VALUE = object()


def type_tests(name, *typ):
    tests = [
        (name, None, VALIDATION_ERROR),
        (name, [], VALIDATION_ERROR),
        (name, object(), VALIDATION_ERROR),
        (name, lambda model: sum, VALIDATION_ERROR),
    ]
    if bool not in typ and int not in typ:
        tests.append((name, True, VALIDATION_ERROR))
        tests.append((name, False, VALIDATION_ERROR))

    if int not in typ:
        tests.append((name, 1, VALIDATION_ERROR))

    if float not in typ:
        tests.append((name, 1.0, VALIDATION_ERROR))

    if datetime not in typ:
        tests.append((name, datetime(2024, 3, 11, 0, 0, 0), VALIDATION_ERROR)),

    if str not in typ:
        tests.append((name, "foo", VALIDATION_ERROR))

    return tests


@pytest.mark.parametrize(
    "prop,value,expect",
    [
        # positive integer
        ("test_class_positive_integer_prop", -1, VALIDATION_ERROR),
        ("test_class_positive_integer_prop", 0, VALIDATION_ERROR),
        ("test_class_positive_integer_prop", 1, 1),
        ("test_class_positive_integer_prop", False, VALIDATION_ERROR),
        ("test_class_positive_integer_prop", True, 1),
        *type_tests("test_class_positive_integer_prop", int),
        # non-negative integer
        ("test_class_nonnegative_integer_prop", -1, VALIDATION_ERROR),
        ("test_class_nonnegative_integer_prop", 0, 0),
        ("test_class_nonnegative_integer_prop", 1, 1),
        ("test_class_nonnegative_integer_prop", False, 0),
        ("test_class_nonnegative_integer_prop", True, 1),
        *type_tests("test_class_nonnegative_integer_prop", int),
        # integer
        ("test_class_integer_prop", -1, -1),
        ("test_class_integer_prop", 0, 0),
        ("test_class_integer_prop", 1, 1),
        ("test_class_integer_prop", False, 0),
        ("test_class_integer_prop", True, 1),
        *type_tests("test_class_integer_prop", int),
        # float
        ("test_class_float_prop", -1, -1.0),
        ("test_class_float_prop", -1.0, -1.0),
        ("test_class_float_prop", 0, 0.0),
        ("test_class_float_prop", 0.0, 0.0),
        ("test_class_float_prop", 1, 1.0),
        ("test_class_float_prop", 1.0, 1.0),
        ("test_class_float_prop", False, 0.0),
        ("test_class_float_prop", True, 1.0),
        *type_tests("test_class_float_prop", int, float),
        # boolean
        ("test_class_boolean_prop", True, True),
        ("test_class_boolean_prop", False, False),
        *type_tests("test_class_boolean_prop", bool),
        # datetime
        (
            # Local time
            "test_class_datetime_scalar_prop",
            lambda _: datetime(2024, 3, 11, 0, 0, 0),
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=TEST_TZ),
        ),
        (
            # Explicit timezone
            "test_class_datetime_scalar_prop",
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone(-timedelta(hours=6))),
            SAME_AS_VALUE,
        ),
        (
            # Explicit timezone
            "test_class_datetime_scalar_prop",
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone(timedelta(hours=0))),
            SAME_AS_VALUE,
        ),
        (
            "test_class_datetime_scalar_prop",
            # UTC
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone.utc),
            SAME_AS_VALUE,
        ),
        (
            "test_class_datetime_scalar_prop",
            # Microseconds are ignored
            lambda _: datetime(2024, 3, 11, 0, 0, 0, 999),
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=TEST_TZ),
        ),
        (
            "test_class_datetime_scalar_prop",
            # Minutes timezone
            datetime(
                2024, 3, 11, 0, 0, 0, tzinfo=timezone(timedelta(hours=-1, minutes=21))
            ),
            SAME_AS_VALUE,
        ),
        (
            "test_class_datetime_scalar_prop",
            # Seconds from timezone are dropped
            datetime(
                2024,
                3,
                11,
                0,
                0,
                0,
                tzinfo=timezone(timedelta(hours=-1, minutes=-21, seconds=-31)),
            ),
            datetime(
                2024, 3, 11, 0, 0, 0, tzinfo=timezone(timedelta(hours=-1, minutes=-21))
            ),
        ),
        *type_tests("test_class_datetime_scalar_prop", datetime),
        # datetimestamp
        (
            # Local time
            "test_class_datetimestamp_scalar_prop",
            lambda _: datetime(2024, 3, 11, 0, 0, 0),
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=TEST_TZ),
        ),
        (
            # Explicit timezone
            "test_class_datetimestamp_scalar_prop",
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone(-timedelta(hours=6))),
            SAME_AS_VALUE,
        ),
        (
            # Explicit timezone
            "test_class_datetimestamp_scalar_prop",
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone(timedelta(hours=0))),
            SAME_AS_VALUE,
        ),
        (
            "test_class_datetimestamp_scalar_prop",
            # UTC
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone.utc),
            SAME_AS_VALUE,
        ),
        (
            "test_class_datetimestamp_scalar_prop",
            # Microseconds are ignored
            datetime(2024, 3, 11, 0, 0, 0, 999, tzinfo=timezone.utc),
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone.utc),
        ),
        (
            "test_class_datetimestamp_scalar_prop",
            # Minutes timezone
            datetime(
                2024, 3, 11, 0, 0, 0, tzinfo=timezone(timedelta(hours=-1, minutes=21))
            ),
            SAME_AS_VALUE,
        ),
        (
            "test_class_datetimestamp_scalar_prop",
            # Seconds from timezone are dropped
            datetime(
                2024,
                3,
                11,
                0,
                0,
                0,
                tzinfo=timezone(timedelta(hours=-1, minutes=-21, seconds=-31)),
            ),
            datetime(
                2024, 3, 11, 0, 0, 0, tzinfo=timezone(timedelta(hours=-1, minutes=-21))
            ),
        ),
        *type_tests("test_class_datetimestamp_scalar_prop", datetime),
        # String
        ("test_class_string_scalar_prop", "foo", "foo"),
        ("test_class_string_scalar_prop", "", ""),
        *type_tests("test_class_string_scalar_prop", str),
        # Named property
        ("named_property", "foo", "foo"),
        ("named_property", "", ""),
        *type_tests("named_property", str),
        # Enumerated value
        (
            "test_class_enum_prop",
            "http://example.org/shacl2code-test/enumType/foo",
            "http://example.org/shacl2code-test/enumType/foo",
        ),
        ("test_class_enum_prop", "foo", VALIDATION_ERROR),
        *type_tests("test_class_enum_prop", str),
        # Object
        ("test_class_class_prop", lambda model: model.test_class(), SAME_AS_VALUE),
        (
            "test_class_class_prop",
            lambda model: model.test_derived_class(),
            SAME_AS_VALUE,
        ),
        (
            "test_class_class_prop",
            lambda model: model.test_another_class(),
            VALIDATION_ERROR,
        ),
        ("test_class_class_prop", lambda model: model.parent_class(), VALIDATION_ERROR),
        ("test_class_class_prop", lambda model: model.test_class.named, SAME_AS_VALUE),
        ("test_class_class_prop", "_:blanknode", "_:blanknode"),
        (
            "test_class_class_prop",
            "http://serialize.example.org/test",
            "http://serialize.example.org/test",
        ),
        *type_tests("test_class_class_prop", str),
        # Pattern validated string
        ("test_class_regex", "foo1", "foo1"),
        ("test_class_regex", "foo2", "foo2"),
        ("test_class_regex", "foo2a", "foo2a"),
        ("test_class_regex", "bar", VALIDATION_ERROR),
        ("test_class_regex", "fooa", VALIDATION_ERROR),
        ("test_class_regex", "afoo1", VALIDATION_ERROR),
        *type_tests("test_class_regex", str),
        # Pattern validated dateTime
        (
            "test_class_regex_datetime",
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone(timedelta(hours=1))),
            SAME_AS_VALUE,
        ),
        (
            "test_class_regex_datetime",
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone(-timedelta(hours=6))),
            VALIDATION_ERROR,
        ),
        (
            "test_class_regex_datetime",
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone.utc),
            VALIDATION_ERROR,
        ),
        (
            "test_class_regex_datetime",
            datetime(2024, 3, 11, 0, 0, 0),
            VALIDATION_ERROR,
        ),
        # Pattern validated dateTimeStamp
        (
            "test_class_regex_datetimestamp",
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone(-timedelta(hours=6))),
            VALIDATION_ERROR,
        ),
        (
            "test_class_regex_datetimestamp",
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone(timedelta(hours=0))),
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone.utc),
        ),
        (
            "test_class_regex_datetimestamp",
            datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone.utc),
            SAME_AS_VALUE,
        ),
        # Property that is a keyword
        ("import_", "foo", "foo"),
        # A property that conflicts with an existing attribute
        ("encode_", "foo", "foo"),
        # Verify that existing attributes cannot be overwritten
        ("encode", "foo", AttributeError),
    ],
)
def test_scalar_prop_validation(model, test_timezone, prop, value, expect):
    c = model.test_class()

    if callable(value):
        value = value(model)

    if expect is SAME_AS_VALUE:
        expect = value

    kwargs = {prop: value}

    for cls in model.test_class, model.test_derived_class:
        c = cls()

        if expect is VALIDATION_ERROR:
            expect = model.ValidationError

        if isinstance(expect, type) and issubclass(expect, Exception):
            with pytest.raises(expect):
                setattr(c, prop, value)

            with pytest.raises(expect):
                c = cls(**kwargs)
        else:
            setattr(c, prop, value)
            assert getattr(c, prop) == expect
            assert type(getattr(c, prop)) is type(expect)

            c = cls(**kwargs)
            assert getattr(c, prop) == expect
            assert type(getattr(c, prop)) is type(expect)


def test_derived_property(model):
    # The test above covers most of the test cases with setting properties, but
    # it doesn't cover if the property is defined in the derived class, so test
    # those here
    c = model.test_derived_class(test_derived_class_string_prop="abc")
    assert c.test_derived_class_string_prop == "abc"

    c.test_derived_class_string_prop = "def"
    assert c.test_derived_class_string_prop == "def"


def list_type_tests(name, *typ):
    tests = [
        # Non list types
        (name, 1, VALIDATION_ERROR),
        (name, 1.0, VALIDATION_ERROR),
        (name, True, VALIDATION_ERROR),
        (name, "foo", VALIDATION_ERROR),
        (name, datetime(2024, 3, 11, 0, 0, 0), VALIDATION_ERROR),
        (name, object(), VALIDATION_ERROR),
        (name, [object()], VALIDATION_ERROR),
        (name, lambda model: sum, VALIDATION_ERROR),
        (name, [sum], VALIDATION_ERROR),
        # Empty list is always allowed
        (name, [], []),
    ]

    if bool not in typ and int not in typ:
        tests.append((name, [True], VALIDATION_ERROR))
        tests.append((name, [False], VALIDATION_ERROR))

    if int not in typ:
        tests.append((name, [1], VALIDATION_ERROR))

    if float not in typ:
        tests.append((name, [1.0], VALIDATION_ERROR))

    if datetime not in typ:
        tests.append((name, [datetime(2024, 3, 11, 0, 0, 0)], VALIDATION_ERROR)),

    if str not in typ:
        tests.append((name, ["foo"], VALIDATION_ERROR))

    return tests


@pytest.mark.parametrize(
    "prop,value,expect",
    [
        # string
        ("test_class_string_list_prop", ["foo", "bar"], ["foo", "bar"]),
        ("test_class_string_list_prop", [""], [""]),
        *list_type_tests("test_class_string_list_prop", str),
        # datetime
        (
            "test_class_datetime_list_prop",
            [
                datetime(2024, 3, 11, 0, 0, 0),
                datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone(-timedelta(hours=6))),
                datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone.utc),
                datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone(timedelta(hours=0))),
                datetime(2024, 3, 11, 0, 0, 0, 999, tzinfo=timezone.utc),
                datetime(
                    2024,
                    3,
                    11,
                    0,
                    0,
                    0,
                    tzinfo=timezone(timedelta(hours=-1, minutes=21)),
                ),
                datetime(
                    2024,
                    3,
                    11,
                    0,
                    0,
                    0,
                    tzinfo=timezone(timedelta(hours=-1, minutes=-21, seconds=-31)),
                ),
            ],
            [
                datetime(2024, 3, 11, 0, 0, 0).astimezone(),
                datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone(-timedelta(hours=6))),
                datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone.utc),
                datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone.utc),
                datetime(2024, 3, 11, 0, 0, 0, tzinfo=timezone.utc),
                datetime(
                    2024,
                    3,
                    11,
                    0,
                    0,
                    0,
                    tzinfo=timezone(timedelta(hours=-1, minutes=21)),
                ),
                datetime(
                    2024,
                    3,
                    11,
                    0,
                    0,
                    0,
                    tzinfo=timezone(timedelta(hours=-1, minutes=-21)),
                ),
            ],
        ),
        *list_type_tests("test_class_datetime_list_prop", datetime),
        # Enumerate type
        (
            "test_class_enum_list_prop",
            [
                "http://example.org/shacl2code-test/enumType/foo",
                "http://example.org/shacl2code-test/enumType/bar",
                "http://example.org/shacl2code-test/enumType/nolabel",
            ],
            [
                "http://example.org/shacl2code-test/enumType/foo",
                "http://example.org/shacl2code-test/enumType/bar",
                "http://example.org/shacl2code-test/enumType/nolabel",
            ],
        ),
        (
            "test_class_enum_list_prop",
            [
                "http://example.org/shacl2code-test/enumType/foo",
                "foo",
            ],
            VALIDATION_ERROR,
        ),
        *list_type_tests("test_class_enum_list_prop", str),
        # Object
        (
            "test_class_class_list_prop",
            lambda model: [
                model.test_class(),
                model.test_derived_class(),
                "_:blanknode",
                "http://serialize.example.org/test",
                "http://serialize.example.org/test",
            ],
            SAME_AS_VALUE,
        ),
        (
            "test_class_class_list_prop",
            lambda model: [model.test_another_class()],
            VALIDATION_ERROR,
        ),
        (
            "test_class_class_list_prop",
            lambda model: [model.parent_class()],
            VALIDATION_ERROR,
        ),
        *list_type_tests("test_class_class_list_prop", str),
        # Pattern validated
        (
            "test_class_regex_list",
            [
                "foo1",
                "foo2",
                "foo2a",
            ],
            [
                "foo1",
                "foo2",
                "foo2a",
            ],
        ),
        ("test_class_regex_list", ["bar"], VALIDATION_ERROR),
        ("test_class_regex_list", ["fooa"], VALIDATION_ERROR),
        ("test_class_regex_list", ["afoo1"], VALIDATION_ERROR),
        *list_type_tests("test_class_regex_list", str),
        # TODO Add more list tests
    ],
)
def test_list_prop_validation(model, prop, value, expect):
    c = model.test_class()

    if callable(value):
        value = value(model)

    if expect is SAME_AS_VALUE:
        expect = value

    kwargs = {prop: value}
    for cls in model.test_class, model.test_derived_class:
        c = cls()

        if expect is VALIDATION_ERROR:
            expect = model.ValidationError

        if isinstance(expect, type) and issubclass(expect, Exception):
            with pytest.raises(expect):
                if value is list:
                    for v in value:
                        getattr(c, prop).append(v)
                else:
                    setattr(c, prop, value)

            with pytest.raises(expect):
                cls(**kwargs)

        else:
            for v in value:
                getattr(c, prop).append(v)

            assert getattr(c, prop) == expect
            for idx, v in enumerate(expect):
                assert getattr(c, prop)[idx] == v
                assert type(getattr(c, prop)[idx]) is type(v)

            setattr(c, prop, value[:])
            assert getattr(c, prop) == expect

            assert list(getattr(c, prop)) == expect

            getattr(c, prop).sort()
            assert getattr(c, prop) == list(sorted(expect))

            setattr(c, prop, [])
            getattr(c, prop).extend(value)
            assert getattr(c, prop) == expect

            setattr(c, prop, [])
            for v in value:
                getattr(c, prop).insert(0, v)
            assert getattr(c, prop) == list(reversed(expect))

            for v in expect:
                assert v in getattr(c, prop)

            c = cls(**kwargs)
            assert getattr(c, prop) == expect


def test_list_proxy_sequence(model):
    c = model.test_class()
    lst = c.test_class_string_list_prop
    assert isinstance(lst, collections.abc.Sequence)
    assert isinstance(lst, collections.abc.MutableSequence)
    assert not hasattr(lst, "__dict__")

    lst.extend(["a", "b", "c"])
    lst += ["d"]
    assert lst == ["a", "b", "c", "d"]
    assert lst.index("c") == 2
    assert lst.count("a") == 1
    assert lst.pop() == "d"
    assert lst.pop(0) == "a"
    lst.remove("b")
    assert lst == ["c"]
    lst.reverse()
    lst.clear()
    assert len(lst) == 0

    # += through the attribute goes via the property setter
    c.test_class_string_list_prop = ["a"]
    c.test_class_string_list_prop += ["b", "c"]
    assert c.test_class_string_list_prop == ["a", "b", "c"]
    with pytest.raises(model.ValidationError):
        c.test_class_string_list_prop += [1]

    # Mixin methods validate element types
    for fn in (
        lambda: lst.__iadd__([1]),
        lambda: lst.extend([1]),
        lambda: lst.insert(0, 1),
        lambda: lst.append(1),
    ):
        with pytest.raises(model.ValidationError):
            fn()
    assert len(lst) == 0


def test_list_proxy_slice_assign_from_iterator(model):
    c = model.test_class()
    lst = c.test_class_string_list_prop
    lst.extend(["a", "b", "c"])

    lst[1:] = (s for s in ["x", "y"])
    assert lst == ["a", "x", "y"]

    with pytest.raises(model.ValidationError):
        lst[:] = iter(["ok", 1])
    assert lst == ["a", "x", "y"]


@timetests.datetime_decode_tests()
def test_datetime_from_string(model, value, expect):
    p = model.DateTimeProp()
    path = model.DataPath()

    if expect is None:
        with pytest.raises(model.ValidationError):
            p.from_string(path, value)
    else:
        v = p.from_string(path, value)
        assert v == expect


@timetests.datetimestamp_decode_tests()
def test_datetimestamp_from_string(model, value, expect):
    p = model.DateTimeStampProp()
    path = model.DataPath()

    if expect is None:
        with pytest.raises(model.ValidationError):
            p.from_string(path, value)
    else:
        v = p.from_string(path, value)
        assert v == expect


@timetests.datetime_encode_tests()
def test_datetime_to_string(model, value, expect):
    p = model.DateTimeProp()
    path = model.DataPath()

    if expect is None:
        with pytest.raises(model.ValidationError):
            p.to_string(path, value)
    else:
        v = p.to_string(path, value)
        assert v == expect
        assert re.match(
            model.DateTimeProp.REGEX, v
        ), f"Value '{v}' does not match regex"


@pytest.mark.parametrize(
    "prop,serkey,value,expect",
    [
        (
            "extensible_class_property",
            "extensible-class/property",
            "foo",
            "foo",
        ),
        (
            "http://example.org/shacl2code-test/extensible-test-prop",
            "http://example.org/shacl2code-test/extensible-test-prop",
            "foo",
            AttributeError,
        ),
    ],
)
def test_extensible_prop(model, test_context_url, prop, serkey, value, expect):
    e = model.extensible_class(extensible_class_required="required")

    if isinstance(expect, type) and issubclass(expect, Exception):
        with pytest.raises(expect):
            setattr(e, prop, value)
    else:
        setattr(e, prop, value)
        assert getattr(e, prop, value) == expect

        s = model.JSONLDSerializer()
        objset = model.SHACLObjectSet()
        objset.add(e)

        data = s.serialize_data(objset)

        assert data == {
            "@context": test_context_url,
            "@type": "extensible-class",
            "extensible-class/required": "required",
            serkey: expect,
        }


@pytest.mark.parametrize(
    "iri,value,expect,ser_data,ser_expect",
    [
        (
            "extensible_class_property",
            "foo",
            KeyError,
            None,
            None,
        ),
        (
            "http://example.org/shacl2code-test/extensible-test-prop",
            "foo",
            SAME_AS_VALUE,
            ["foo"],
            ["foo"],
        ),
        (
            "http://example.org/shacl2code-test/extensible-test-prop",
            1,
            SAME_AS_VALUE,
            [1],
            [1],
        ),
        (
            "http://example.org/shacl2code-test/extensible-test-prop",
            1.123,
            SAME_AS_VALUE,
            ["1.123"],
            [1.123],
        ),
        (
            "http://example.org/shacl2code-test/extensible-test-prop",
            object(),
            SAME_AS_VALUE,
            ENCODE_ERROR,
            None,
        ),
        (
            "http://example.org/shacl2code-test/extensible-test-prop",
            [1, "foo", 1.123],
            SAME_AS_VALUE,
            [1, "foo", "1.123"],
            [1, "foo", 1.123],
        ),
        (
            "http://example.org/shacl2code-test/extensible-test-prop",
            [object()],
            SAME_AS_VALUE,
            ENCODE_ERROR,
            None,
        ),
    ],
)
def test_extensible_iri(
    model, test_context_url, iri, value, expect, ser_data, ser_expect
):
    e = model.extensible_class(extensible_class_required="required")

    if expect is SAME_AS_VALUE:
        expect = value

    if ser_data is SAME_AS_VALUE:
        ser_data = value

    if ser_expect is SAME_AS_VALUE:
        ser_expect = value

    if isinstance(expect, type) and issubclass(expect, Exception):
        with pytest.raises(expect):
            e[iri] = value
    else:
        e[iri] = value
        assert e[iri] == expect
        assert (None, iri, None) in e.property_keys()

        s = model.JSONLDSerializer()
        objset = model.SHACLObjectSet()
        objset.add(e)

        if ser_data is VALIDATION_ERROR:
            ser_data = model.ValidationError
        elif ser_data is ENCODE_ERROR:
            ser_data = model.EncodeError

        if isinstance(ser_data, type) and issubclass(ser_data, Exception):
            with pytest.raises(ser_data):
                data = s.serialize_data(objset)
        else:
            data = s.serialize_data(objset)
            assert data == {
                "@context": test_context_url,
                "@type": "extensible-class",
                "extensible-class/required": "required",
                iri: ser_data,
            }

            objset = model.SHACLObjectSet()
            d = model.JSONLDDeserializer()
            d.deserialize_data(data, objset)

            e = objset.objects.pop()
            assert e[iri] == ser_expect

        del e[iri]
        with pytest.raises(KeyError):
            e[iri]


def test_extensible_deserialize(model, test_context_url):
    def deserialize_extension(ext_data):
        d = model.JSONLDDeserializer()
        objset = model.SHACLObjectSet()
        d.deserialize_data(
            {
                "@context": test_context_url,
                "@type": "link-class",
                "link-class-extensible": ext_data,
            },
            objset,
        )
        return objset

    class ClosedExtension(model.extensible_class):
        CLOSED = True
        TYPE = "http://example.org/shacl2code-test/closed-class"

    class OpenExtension(model.extensible_class):
        TYPE = "http://example.org/shacl2code-test/open-class"

    TEST_TYPE = "http://example.org/shacl2code-test/test-extensible"
    TEST_IRI = "http://example.org/shacl2code-test/test-key"
    TEST_ID = "http://example.org/shacl2code-test/test-id"

    objset = deserialize_extension(
        {
            "@type": TEST_TYPE,
            "@id": TEST_ID,
            TEST_IRI: "foo",
        }
    )
    obj = objset.find_by_id(TEST_ID)
    assert obj is not None
    assert isinstance(obj, model.extensible_class)

    assert (None, TEST_IRI, None) in obj.property_keys()
    assert obj[TEST_IRI] == "foo"
    assert obj.get_type() == TEST_TYPE
    assert obj.get_compact_type() is None

    with pytest.raises(model.DecodeError):
        deserialize_extension(
            {
                "@type": TEST_TYPE,
                "@id": TEST_ID,
                "not-an-iri": "foo",
            }
        )

    with pytest.raises(model.DecodeError):
        deserialize_extension(
            {
                "@type": TEST_TYPE,
                "@id": TEST_ID,
                "_:blank": "foo",
            }
        )

    objset = deserialize_extension(
        {
            "@type": "http://example.org/shacl2code-test/closed-class",
            "@id": TEST_ID,
        }
    )
    obj = objset.find_by_id(TEST_ID)
    assert obj is not None
    assert isinstance(obj, ClosedExtension)
    assert obj.get_type() == "http://example.org/shacl2code-test/closed-class"
    assert obj.get_compact_type() is None

    # Derived object is closed and cannot have arbitrary IRI assignment
    with pytest.raises(KeyError):
        obj[TEST_IRI] = "foo"

    objset = deserialize_extension(
        {
            "@type": "http://example.org/shacl2code-test/open-class",
            "@id": TEST_ID,
        }
    )
    obj = objset.find_by_id(TEST_ID)
    assert obj is not None
    assert isinstance(obj, OpenExtension)
    assert obj.get_type() == "http://example.org/shacl2code-test/open-class"
    assert obj.get_compact_type() is None

    # Derived object is open and can have arbitrary assignments
    obj[TEST_IRI] = "foo"


def test_enum_named_individuals(model):
    assert type(model.enumType.foo) is str
    assert model.enumType.foo == "http://example.org/shacl2code-test/enumType/foo"

    c = model.test_class()

    assert model.enumType.NAMED_INDIVIDUALS == {
        "foo": "http://example.org/shacl2code-test/enumType/foo",
        "bar": "http://example.org/shacl2code-test/enumType/bar",
        "nolabel": "http://example.org/shacl2code-test/enumType/nolabel",
    }

    for name, value in model.enumType.NAMED_INDIVIDUALS.items():
        c.test_class_enum_prop = value
        assert getattr(model.enumType, name) == value


@pytest.mark.parametrize(
    "checker",
    [
        ["mypy"],
        ["pyright"],
        ["pyrefly", "check", "-p", "default"],
    ],
)
def test_named_individual_is_class_variable(python_model_env, tmp_path, checker):
    """
    The binding stores each named individual as an IRI string on its class.
    Assigning one through an instance raises at runtime, so type checkers
    must reject it too.
    """
    env, module_name = python_model_env
    script_path = tmp_path / "script.py"
    script_path.write_text(textwrap.dedent(f"""\
        import {module_name}

        print({module_name}.test_class.named)
        o = {module_name}.test_class()
        o.named = "x"
        """))

    p = subprocess.run(
        checker + [str(script_path)],
        encoding="utf-8",
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    assert p.returncode != 0, p.stdout
    assert re.search(r"script\.py:5\b", p.stdout), p.stdout


def test_mandatory_properties(model, tmp_path):
    """
    Tests that property cardinality (e.g. min count & max count) is checked when
    writing out a file
    """
    s = model.JSONLDSerializer()
    outfile = tmp_path / "test.json"

    def base_obj():
        c = model.test_class_required()
        c.test_class_required_string_scalar_prop = "foo"
        c.test_class_required_string_list_prop = ["bar", "baz"]
        return c

    # First validate that the base object is actually valid
    c = base_obj()
    with outfile.open("wb") as f:
        s.write(model.SHACLObjectSet([c]), f)

    # Required scalar property
    c = base_obj()
    del c.test_class_required_string_scalar_prop
    with outfile.open("wb") as f:
        with pytest.raises(model.ValidationError):
            s.write(model.SHACLObjectSet([c]), f)

    # Array that is deleted
    c = base_obj()
    del c.test_class_required_string_list_prop
    with outfile.open("wb") as f:
        with pytest.raises(model.ValidationError):
            s.write(model.SHACLObjectSet([c]), f)

    # Array initialized to empty list
    c = base_obj()
    c.test_class_required_string_list_prop = []
    with outfile.open("wb") as f:
        with pytest.raises(model.ValidationError):
            s.write(model.SHACLObjectSet([c]), f)

    # Array with too many items
    c = base_obj()
    c.test_class_required_string_list_prop.append("too many")
    with outfile.open("wb") as f:
        with pytest.raises(model.ValidationError):
            s.write(model.SHACLObjectSet([c]), f)


def test_iri(model, roundtrip):
    doc = model.SHACLObjectSet()
    with roundtrip.open("r") as f:
        deserializer = model.JSONLDDeserializer()
        deserializer.read(f, doc)

    c = doc.find_by_id("http://serialize.example.com/test")
    assert isinstance(c, model.test_class)

    assert c._IRI["_id"] == "@id"
    assert (
        c._IRI["named_property"]
        == "http://example.org/shacl2code-test/test-class/named-property"
    )

    for name, iri in c._IRI.items():
        assert c[iri] == getattr(c, name)

    with pytest.raises(KeyError):
        c._IRI["foo"]

    assert "foo" not in c._IRI


def test_shacl(roundtrip):
    from rdflib import RDF, URIRef

    data = rdflib.Graph()
    data.parse(roundtrip)

    # We need to add the referenced non-shape object, otherwise SHACL will
    # complain it is missing
    data.add(
        (
            URIRef("http://serialize.example.com/non-shape"),
            RDF.type,
            URIRef("http://example.org/shacl2code-test/non-shape-class"),
        )
    )

    conforms, result_graph, result_text = pyshacl.validate(
        data,
        shacl_graph=str(TEST_MODEL),
        ont_graph=str(TEST_MODEL),
    )
    assert conforms, result_text


def test_single_register(model):
    # Ensures that class property registration is only called once
    assert model.test_class._NEEDS_REG
    c1 = model.test_class()
    assert not model.test_class._NEEDS_REG

    c2 = model.test_class()
    assert not model.test_class._NEEDS_REG

    c1.test_class_string_scalar_prop = "abc"
    c2.test_class_string_scalar_prop = "def"

    assert c1.test_class_string_scalar_prop == "abc"
    assert c2.test_class_string_scalar_prop == "def"

    assert model.test_derived_class._NEEDS_REG
    _ = model.test_derived_class()
    assert not model.test_derived_class._NEEDS_REG

    _ = model.test_derived_class()
    assert not model.test_derived_class._NEEDS_REG


def test_objset_foreach_type(model, roundtrip):
    objset = model.SHACLObjectSet()

    EXTENSION_ID = "http://example.org/shacl2code-test/custom-extension"

    class Extension(model.extensible_class):
        TYPE = "http://example.org/shacl2code-test/custom-extension-class"

    with roundtrip.open("r") as f:
        model.JSONLDDeserializer().read(f, objset)

    objset.add(Extension(_id=EXTENSION_ID))

    expect = set()

    expect.add(objset.find_by_id("http://serialize.example.com/test"))
    expect.add(objset.find_by_id("http://serialize.example.com/nested-parent"))
    expect.add(
        objset.find_by_id(
            "http://serialize.example.com/test-named-individual-reference"
        )
    )
    expect.add(
        objset.find_by_id(
            "http://serialize.example.com/nested-parent"
        ).test_class_class_prop
    )
    expect.add(objset.find_by_id("http://serialize.example.com/test-special-chars"))
    assert expect != {None}

    assert set(objset.foreach_type(model.test_class, match_subclass=False)) == expect
    assert set(objset.foreach_type("test-class", match_subclass=False)) == expect
    assert (
        set(
            objset.foreach_type(
                "http://example.org/shacl2code-test/test-class", match_subclass=False
            )
        )
        == expect
    )

    expect.add(objset.find_by_id("http://serialize.example.com/required"))
    expect.add(objset.find_by_id("http://serialize.example.com/test-derived"))
    assert expect != {None}

    assert set(objset.foreach_type(model.test_class, match_subclass=True)) == expect
    assert set(objset.foreach_type("test-class", match_subclass=True)) == expect
    assert (
        set(
            objset.foreach_type(
                "http://example.org/shacl2code-test/test-class", match_subclass=True
            )
        )
        == expect
    )

    expect = set()
    assert (
        set(objset.foreach_type(model.extensible_class, match_subclass=False)) == expect
    )
    assert set(objset.foreach_type("extensible-class", match_subclass=False)) == expect
    assert (
        set(
            objset.foreach_type(
                "http://example.org/shacl2code-test/extensible-class",
                match_subclass=False,
            )
        )
        == expect
    )

    expect.add(objset.find_by_id(EXTENSION_ID))
    assert expect != {None}

    assert (
        set(objset.foreach_type(model.extensible_class, match_subclass=True)) == expect
    )
    assert set(objset.foreach_type("extensible-class", match_subclass=True)) == expect
    assert (
        set(
            objset.foreach_type(
                "http://example.org/shacl2code-test/extensible-class",
                match_subclass=True,
            )
        )
        == expect
    )

    assert set(objset.foreach_type(Extension, match_subclass=False)) == expect
    assert (
        set(
            objset.foreach_type(
                "http://example.org/shacl2code-test/custom-extension-class",
                match_subclass=False,
            )
        )
        == expect
    )

    # Test that concrete classes derived from abstract classes can be iterated
    expect = set()
    assert (
        set(objset.foreach_type(model.abstract_class, match_subclass=False)) == expect
    )

    expect.add(objset.find_by_id("http://serialize.example.com/concrete-class"))
    assert expect != {None}
    assert set(objset.foreach_type(model.abstract_class, match_subclass=True)) == expect


def test_objset_remove(model):
    """
    Tests that removing an object from the object set works correctly
    """
    obj1 = model.test_class(_id="https://example.org/obj1")
    obj2 = model.test_class(_id="https://example.org/obj2")

    objset = model.SHACLObjectSet([obj1, obj2])
    assert obj1 in objset
    assert obj2 in objset

    objset.remove(obj1)

    assert obj1 not in objset
    assert obj2 in objset


def test_objset_remove_not_existing(model):
    """
    Tests that removing an object that is not in the object set does not
    raise an error. It should just do nothing silently.
    """
    obj = model.test_class(_id="https://example.org/obj")
    objset = model.SHACLObjectSet()

    objset.remove(obj)


def test_objset_remove_invalid_type(model):
    """
    Tests that removing an object that is not a SHACLObject raises a TypeError
    """
    objset = model.SHACLObjectSet()

    with pytest.raises(TypeError):
        objset.remove("not-a-shacl-object")


@pytest.mark.parametrize(
    "abstract,concrete",
    [
        ("abstract_class", "concrete_class"),
        ("abstract_spdx_class", "concrete_spdx_class"),
        ("abstract_sh_class", "concrete_sh_class"),
    ],
)
def test_abstract_classes(model, abstract, concrete):
    # Test that abstract classes cannot be implemented
    with pytest.raises(NotImplementedError):
        cls = getattr(model, abstract)
        cls()

    # Test that concrete classes derived from abstract classes can be
    # implemented
    cls = getattr(model, concrete)
    cls()


def test_required_abstract_class_property(model, tmp_path):
    # Test that a class with a required property that references an abstract
    # class can be instantiated
    c = model.required_abstract()
    assert c.required_abstract_abstract_class_prop is None

    outfile = tmp_path / "out.json"
    objset = model.SHACLObjectSet()
    objset.add(c)
    s = model.JSONLDSerializer()

    # Attempting to serialize without assigning the property should fail
    with outfile.open("wb") as f:
        with pytest.raises(model.ValidationError):
            s.write(objset, f, indent=4)

    # Assigning a concrete class should succeed and allow serialization
    c.required_abstract_abstract_class_prop = model.concrete_class()
    with outfile.open("wb") as f:
        s.write(objset, f, indent=4)

    # Deleting an abstract class property should return it to None
    del c.required_abstract_abstract_class_prop
    assert c.required_abstract_abstract_class_prop is None


def test_extensible_abstract_class(model):
    class Extension(model.extensible_abstract_class):
        TYPE = "http://example.org/shacl2code-test/custom-extension-class"

    # Test that an extensible abstract class cannot be created
    with pytest.raises(NotImplementedError):
        model.extensible_abstract_class()

    # Test that a class derived from an abstract extensible class can be
    # created
    Extension()


def test_named_individual(model, roundtrip):
    objset = model.SHACLObjectSet()
    with roundtrip.open("r") as f:
        d = model.JSONLDDeserializer()
        d.read(f, objset)

    c = objset.find_by_id(
        "http://serialize.example.com/test-named-individual-reference"
    )
    assert c is not None
    assert c.test_class_class_prop == model.test_class.named

    assert model.test_class.named not in objset.missing_ids


def test_missing_ids(model, roundtrip):
    objset = model.SHACLObjectSet()
    with roundtrip.open("r") as f:
        d = model.JSONLDDeserializer()
        d.read(f, objset)

    assert objset.missing_ids == {
        "http://serialize.example.com/non-shape",
    }


def _next_line():
    """File and next line of the caller, where a warning should point."""
    f = sys._getframe(1)
    return (f.f_code.co_filename, f.f_lineno + 1)


def test_deprecated_class(model):
    with pytest.deprecated_call() as w:
        loc = _next_line()
        model.test_deprecated_class()
    assert [(r.filename, r.lineno) for r in w] == [loc]


def test_deprecated_property(model):
    with pytest.warns(DeprecationWarning):
        c = model.test_deprecated_class()

    with pytest.deprecated_call() as w:
        loc = _next_line()
        c.test_deprecated_class_deprecated_string_prop = "foo"
    assert [(r.filename, r.lineno) for r in w] == [loc]

    # Class and property warnings
    with pytest.deprecated_call() as w:
        loc = _next_line()
        model.test_deprecated_class(test_deprecated_class_deprecated_string_prop="foo")
    assert [(r.filename, r.lineno) for r in w] == [loc, loc]


def test_deprecated_read_warns_at_caller(model, tmp_path):
    with pytest.deprecated_call():
        c = model.test_deprecated_class(
            test_deprecated_class_deprecated_string_prop="x"
        )
    f = tmp_path / "out.json"
    with f.open("wb") as fp:
        model.JSONLDSerializer().write(model.SHACLObjectSet([c]), fp)

    with pytest.deprecated_call() as w, f.open("rb") as fp:
        loc = _next_line()
        model.JSONLDDeserializer().read(fp, model.SHACLObjectSet())
    assert [(r.filename, r.lineno) for r in w] == [loc, loc]


@jsonvalidation.context_tests()
def test_objset_context(model, context, expanded, compacted):
    objset = model.SHACLObjectSet()
    objset.context = context

    assert objset.compact_iri(expanded, expanded) == compacted
    assert expanded == objset.expand_iri(compacted, compacted)


def test_slots(model):
    assert model.model._USE_SLOTS


def test_slots_yes(tmp_path):
    output_dir = tmp_path / "output"
    shacl2code_generate(["--input", TEST_MODEL], ["--use-slots", "yes"], output_dir)
    text = (output_dir / "model.py").read_text()
    assert "_USE_SLOTS = True" in text


def test_slots_no(tmp_path):
    output_dir = tmp_path / "output"
    shacl2code_generate(["--input", TEST_MODEL], ["--use-slots", "no"], output_dir)
    text = (output_dir / "model.py").read_text()
    assert "_USE_SLOTS = False" in text


RESERVED_WORDS_MODEL = DATA_DIR / "reserved-words.ttl"


@pytest.mark.parametrize(
    "checker",
    [
        pytest.param(["mypy"], id="mypy"),
        pytest.param(["pyright"], id="pyright"),
        pytest.param(["pyrefly", "check", "-p", "default"], id="pyrefly"),
    ],
)
def test_reserved_words_type_check(tmp_path, checker):
    """
    The stub type-checks when member names shadow names it uses
    """
    output_dir = tmp_path / "pymodel"
    shacl2code_generate(["--input", RESERVED_WORDS_MODEL], [], output_dir)
    subprocess.run(
        checker + [f for f in output_dir.iterdir() if f.suffix == ".pyi"],
        encoding="utf-8",
        check=True,
    )


def test_varname_reserved_words(tmp_path):
    """
    varname() must append '_' to property names that collide with
    SHACLOBJECT_RESERVED_WORDS or Python keywords so that the generated
    ClassProp pyname, the __init__ kwargs, and _OBJ_PY_PROPS keys all agree.
    """
    output_dir = tmp_path / "temp_rwmodel"
    shacl2code_generate(["--input", RESERVED_WORDS_MODEL], [], output_dir)

    # Generated source must contain the renamed names, not the originals
    text = (output_dir / "model.py").read_text()
    for renamed in ("get_id_", "set_id_", "encode_", "class_", "ONTOLOGY_", "CLOSED_"):
        assert (
            renamed in text
        ), f"expected renamed property '{renamed}' in generated code"
    for original in (
        '"get_id"',
        '"set_id"',
        '"encode"',
        '"class"',
        '"ONTOLOGY"',
        '"CLOSED"',
    ):
        assert (
            f"ClassProp({original}," not in text
        ), f"unrenamed property {original} found as ClassProp pyname"

    # Import the generated module and exercise the renamed properties
    old_path = sys.path[:]
    sys.path.append(str(tmp_path))
    try:
        import temp_rwmodel as m  # noqa: PLC0415

        cls = m.SHACLObject.CLASSES["http://example.org/shacl2code-test/test-rw-class"]

        # Renamed kwargs must work at construction time
        obj = cls(
            get_id_="a",
            set_id_="b",
            encode_="c",
            class_="d",
            ONTOLOGY_="e",
            CLOSED_="f",
        )
        assert obj.get_id_ == "a"
        assert obj.set_id_ == "b"
        assert obj.encode_ == "c"
        assert obj.class_ == "d"
        assert obj.ONTOLOGY_ == "e"
        assert obj.CLOSED_ == "f"

        assert cls.ONTOLOGY is None

        # SHACLObject.get_id() must still return the object IRI,
        # not the value of the prop (get_id_)
        assert obj.get_id() is None
        obj.set_id("http://example.org/shacl2code-test/obj")
        assert obj.get_id() == "http://example.org/shacl2code-test/obj"
    finally:
        sys.path = old_path
        for mod in list(sys.modules):
            if mod == "rwmodel" or mod.startswith("rwmodel."):
                del sys.modules[mod]


def _module_level_defs(path):
    """Public names defined (not imported) at module level of a .py file."""
    names = set()

    def walk(body):
        for n in body:
            if isinstance(n, (ast.ClassDef, ast.FunctionDef)):
                names.add(n.name)
            elif isinstance(n, ast.Assign):
                names.update(t.id for t in n.targets if isinstance(t, ast.Name))
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                names.add(n.target.id)
            elif isinstance(n, ast.Try):
                # rdflib classes live in a try/except ImportError block
                walk(n.body)

    walk(ast.parse(Path(path).read_text()).body)
    return {n for n in names if not n.startswith("_") and n != "__all__"}


def test_model_all_matches_public_symbols(model):
    """
    __all__ must list exactly the module's own public symbols, so that
    `from .model import *` cannot re-export imported names.

    stubtest already checks __all__ against the stub, but not against what
    the module actually defines.
    """
    mm = model.model

    assert len(mm.__all__) == len(set(mm.__all__)), (
        f"duplicate entries in __all__: "
        f"{sorted(n for n in mm.__all__ if mm.__all__.count(n) > 1)}"
    )

    defined = _module_level_defs(mm.__file__)
    assert set(mm.__all__) == defined, (
        f"missing from __all__: {sorted(defined - set(mm.__all__))}; "
        f"in __all__ but not defined: {sorted(set(mm.__all__) - defined)}"
    )

    # Star-import must expose exactly __all__
    ns = {}
    exec(f"from {mm.__name__} import *", ns)  # noqa: S102
    exported = {n for n in ns if not n.startswith("__")}
    assert exported == set(mm.__all__)
    leaked = sorted(n for n in exported if isinstance(ns[n], types.ModuleType))
    assert not leaked, f"modules leaked by star-import: {leaked}"


def test_reserved_words_cover_shaclobject_names(model):
    """
    SHACLOBJECT_RESERVED_WORDS must cover every name a generated property
    could collide with: the attributes emitted into each generated class body,
    plus those inherited from SHACLObject / SHACLExtensibleObject.
    """
    mm = model.model

    emitted = set()
    for node in ast.parse(Path(mm.__file__).read_text()).body:
        if not isinstance(node, ast.ClassDef):
            continue
        if not any(
            isinstance(b, ast.Name) and b.id.endswith("SHACLObject") for b in node.bases
        ):
            continue
        for st in node.body:
            if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                emitted.add(st.target.id)
            elif isinstance(st, ast.Assign):
                emitted |= {t.id for t in st.targets if isinstance(t, ast.Name)}

    inherited = {
        k for cls in (mm.SHACLObject, mm.SHACLExtensibleObject) for k in dir(cls)
    }
    required = {n for n in emitted | inherited if not n.startswith("_")}

    assert required, "found no class-level names to check"
    missing = sorted(required - SHACLOBJECT_RESERVED_WORDS)
    assert not missing, f"not in SHACLOBJECT_RESERVED_WORDS: {missing}"


def test_extensible_properties(model, test_context_url):

    class Extension(model.extensible_class):
        TYPE = "http://example.org/shacl2code-test/extension"
        PROPERTIES = [
            model.ClassProp(
                "string_prop",
                lambda: model.StringProp(),
                "http://example.org/shacl2code-test/string-prop",
                min_count=1,
            ),
        ]

    DATA = {
        "@context": [
            test_context_url,
            {
                "prefix": "http://example.org/shacl2code-test/",
            },
        ],
        "@graph": [
            {
                "@type": "prefix:extension",
                "@id": "prefix:e",
                "prefix:string-prop": "foo",
                "extensible-class/required": "required",
                "prefix:extra-data": ["bar"],
            }
        ],
    }

    objset = model.SHACLObjectSet()
    d = model.JSONLDDeserializer()
    d.deserialize_data(DATA, objset)

    e = objset.find_by_id("http://example.org/shacl2code-test/e")
    assert e
    assert isinstance(e, Extension)
    assert e.string_prop == "foo"
    assert e["http://example.org/shacl2code-test/string-prop"] == "foo"
    assert e._id == "http://example.org/shacl2code-test/e"
    assert e["http://example.org/shacl2code-test/extra-data"] == ["bar"]

    # Ensure the context is preserved
    s = model.JSONLDSerializer()
    assert s.serialize_data(objset, True) == DATA


def test_custom_objset_index(model, test_context_url):
    # Creates a derived objectset that indexes objects based on a property
    class ObjectSet(model.SHACLObjectSet):
        def create_index(self):
            self.obj_by_string_prop = {}
            super().create_index()

        def add_index(self, obj):
            super().add_index(obj)
            if isinstance(obj, model.test_class):
                self.obj_by_string_prop[obj.test_class_string_scalar_prop] = obj

    objset = ObjectSet()
    d = model.JSONLDDeserializer()
    d.deserialize_data(
        {
            "@context": test_context_url,
            "@graph": [
                {
                    "@type": "test-class",
                    "@id": "https://example.com/test-class-1",
                    "test-class/string-scalar-prop": "first",
                },
                {
                    "@type": "test-class",
                    "@id": "https://example.com/test-class-2",
                    "test-class/string-scalar-prop": "second",
                },
            ],
        },
        objset,
    )

    first = objset.find_by_id("https://example.com/test-class-1")
    assert first

    second = objset.find_by_id("https://example.com/test-class-2")
    assert second

    assert objset.obj_by_string_prop == {
        "first": first,
        "second": second,
    }


def test_metadata(model):
    c = model.test_class()
    c._metadata["foo"] = "bar"
    c._metadata["baz"] = "bat"
    assert c._metadata == {
        "foo": "bar",
        "baz": "bat",
    }

    c._metadata = {
        "foo2": "bar2",
        "baz2": "bat2",
    }

    assert c._metadata == {
        "foo2": "bar2",
        "baz2": "bat2",
    }


def test_object_iter(model):
    o = model.test_class()
    o._id = "http://example.com/link-class"
    o.test_class_string_scalar_prop = "foo"
    o.test_class_string_list_prop = ["a", "b"]
    o.test_class_boolean_prop = True

    data = {k: o[k] for k in o}

    assert data == {
        "@id": "http://example.com/link-class",
        "http://example.org/shacl2code-test/encode": None,
        "http://example.org/shacl2code-test/import": None,
        "http://example.org/shacl2code-test/test-class/anyuri-prop": None,
        "http://example.org/shacl2code-test/test-class/boolean-prop": True,
        "http://example.org/shacl2code-test/test-class/class-list-prop": [],
        "http://example.org/shacl2code-test/test-class/class-prop": None,
        "http://example.org/shacl2code-test/test-class/class-prop-no-class": None,
        "http://example.org/shacl2code-test/test-class/datetime-list-prop": [],
        "http://example.org/shacl2code-test/test-class/datetime-scalar-prop": None,
        "http://example.org/shacl2code-test/test-class/datetimestamp-scalar-prop": None,
        "http://example.org/shacl2code-test/test-class/enum-list-prop": [],
        "http://example.org/shacl2code-test/test-class/enum-prop": None,
        "http://example.org/shacl2code-test/test-class/enum-prop-no-class": None,
        "http://example.org/shacl2code-test/test-class/float-prop": None,
        "http://example.org/shacl2code-test/test-class/integer-prop": None,
        "http://example.org/shacl2code-test/test-class/named-property": None,
        "http://example.org/shacl2code-test/test-class/non-shape": None,
        "http://example.org/shacl2code-test/test-class/nonnegative-integer-prop": None,
        "http://example.org/shacl2code-test/test-class/positive-integer-prop": None,
        "http://example.org/shacl2code-test/test-class/regex": None,
        "http://example.org/shacl2code-test/test-class/regex-datetime": None,
        "http://example.org/shacl2code-test/test-class/regex-datetimestamp": None,
        "http://example.org/shacl2code-test/test-class/regex-list": [],
        "http://example.org/shacl2code-test/test-class/split-string-prop": None,
        "http://example.org/shacl2code-test/test-class/string-list-no-datatype": [],
        "http://example.org/shacl2code-test/test-class/string-list-prop": ["a", "b"],
        "http://example.org/shacl2code-test/test-class/string-scalar-prop": "foo",
    }


def test_extensible_context(model, roundtrip):
    # Test that extensible object IDs and properties account for the context
    objset = model.SHACLObjectSet()
    d = model.JSONLDDeserializer()
    with open(roundtrip, "r") as f:
        d.read(f, objset)

    o = objset.find_by_id("http://serialize.example.com/test-uses-extensible-abstract")
    assert o is not None, "Unable to find object"

    p = o.uses_extensible_abstract_class_prop
    assert p is not None, "Object does not have expected property"

    assert (
        p.get_type() == "http://serialize.example.com/custom-extensible"
    ), "Property does not have expected type"

    assert p["http://custom-prop.example.com/prop"], "Unable to find property value"


def test_object_prop_set_coercion(model):
    """
    Tests that ObjectProp.set() inherently respects and retains both
    raw string IRIs and actual SHACLObject instances securely without
    coercing the object prematurely into a string representation.
    """
    c = model.test_class()

    # Assigning string should remain string
    c.test_class_class_prop = "http://example.org/shacl2code-test/assigned-iri"
    assert isinstance(c.test_class_class_prop, str)
    assert c.test_class_class_prop == "http://example.org/shacl2code-test/assigned-iri"

    # Assigning an object should preserve the object instance without str() coercion
    embedded_obj = model.test_class(
        _id="http://example.org/shacl2code-test/embedded-obj"
    )
    c.test_class_class_prop = embedded_obj
    assert isinstance(c.test_class_class_prop, model.test_class)  # check if same class
    assert c.test_class_class_prop is embedded_obj  # check if same object


def test_introspection(model):
    """
    Tests that defined properties on a class are discoverable
    through Python's introspection mechanisms (e.g., dir()).

    dir() is one of the primary sources for the tab-completion feature in
    Python REPLs and IDEs.
    """
    c = model.test_class()
    props = dir(c)

    # Standard SHACLObject properties
    assert "ID_ALIAS" in props
    assert "NODE_KIND" in props

    # Added properties from test model
    assert "test_class_boolean_prop" in props
    assert "test_class_class_prop" in props
    assert "test_class_integer_prop" in props
    assert "test_class_string_scalar_prop" in props
    assert "test_class_string_list_prop" in props


def test_introspection_extensible(model):
    """
    Tests that defined properties on an extensible class are discoverable
    through Python's introspection mechanisms (e.g., dir()).

    Extensible properties set by IRI are not expected to appear in dir()
    since they are only known at runtime by IRI, not by Python name.
    """
    c = model.extensible_class(extensible_class_required="required")
    props = dir(c)

    # Standard SHACLObject properties
    assert "ID_ALIAS" in props
    assert "NODE_KIND" in props

    # Inherited properties from link_class (extensible_class extends link_class)
    assert "link_class_link_prop" in props
    assert "link_class_link_prop_no_class" in props
    assert "link_class_link_list_prop" in props
    assert "link_class_tag" in props

    # Properties defined on extensible_class itself
    assert "extensible_class_property" in props
    assert "extensible_class_required" in props

    # IRI-keyed extensible properties must NOT appear in dir()
    c["http://example.org/shacl2code-test/extensible-test-prop"] = "test-value"
    assert "http://example.org/shacl2code-test/extensible-test-prop" not in dir(c)


def test_version(model):
    """
    Tests that the version string is correctly mapped.
    """
    from shacl2code.util import convert_version_string

    assert model.VERSION_STRING == MODEL_VERSION
    assert model.VERSION == convert_version_string(MODEL_VERSION)


def test_ontology(model):
    classes = list(model.SHACLObject.CLASSES.values())
    assert classes
    for c in classes:
        assert c.ONTOLOGY is not None


def test_prerelease_warning(model):
    model.SHACL2CODE_TEST.is_prerelease = True

    with pytest.warns(FutureWarning) as w:
        loc = _next_line()
        model.test_class()
    assert [(r.filename, r.lineno) for r in w] == [loc]


def test_pre_release_cli_option(tmp_path_factory, test_context_url):
    tmp_directory = tmp_path_factory.mktemp("prerelease_test")
    module_name = "pymodel_prerelease"
    output_dir = tmp_directory / module_name
    shacl2code_generate(
        [
            "--input",
            str(TEST_MODEL),
            "--context",
            test_context_url,
            "--pre-release",
        ],
        [
            "--version",
            MODEL_VERSION,
        ],
        output_dir,
    )

    sys.path.append(str(tmp_directory))
    try:
        m = importlib.import_module(module_name)
        assert m.SHACL2CODE_TEST.is_prerelease is True
        assert m.IS_PRERELEASE is True
    finally:
        sys.path.remove(str(tmp_directory))
        for mod in list(sys.modules):
            if mod == module_name or mod.startswith(module_name + "."):
                del sys.modules[mod]


def test_no_pre_release_cli_option(tmp_path, test_context_url):
    ttl_content = """
@base <http://example.org/shacl2code-test/> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix sh-to-code: <https://jpewdev.github.io/shacl2code/schema#> .

<http://example.org/shacl2code-test> a owl:Ontology ;
    rdfs:comment "A test ontology" ;
    rdfs:label "shacl2code-test" ;
    owl:versionInfo "1.0.0" ;
    sh-to-code:isPreRelease true .
"""
    ttl_file = tmp_path / "prerelease.ttl"
    ttl_file.write_text(ttl_content)

    module_name = "pymodel_default_true"
    output_dir = tmp_path / module_name
    shacl2code_generate(
        [
            "--input",
            str(ttl_file),
            "--context",
            test_context_url,
        ],
        [
            "--version",
            MODEL_VERSION,
        ],
        output_dir,
    )

    sys.path.append(str(tmp_path))
    try:
        m = importlib.import_module(module_name)
        assert m.SHACL2CODE_TEST.is_prerelease is True
        assert m.IS_PRERELEASE is True
    finally:
        sys.path.remove(str(tmp_path))

    module_name_no = "pymodel_no_prerelease"
    output_dir_no = tmp_path / module_name_no
    shacl2code_generate(
        [
            "--input",
            str(ttl_file),
            "--context",
            test_context_url,
            "--no-pre-release",
        ],
        [
            "--version",
            MODEL_VERSION,
        ],
        output_dir_no,
    )

    sys.path.append(str(tmp_path))
    try:
        m = importlib.import_module(module_name_no)
        assert m.SHACL2CODE_TEST.is_prerelease is False
        assert m.IS_PRERELEASE is False
    finally:
        sys.path.remove(str(tmp_path))


ONTOLOGY_A = """<http://example.org/a> a owl:Ontology ;
    rdfs:label "onto a" ; sh-to-code:isPreRelease false ."""
ONTOLOGY_B = """<http://example.org/b> a owl:Ontology ;
    rdfs:label "onto b" ; sh-to-code:isPreRelease true ."""


@pytest.mark.parametrize(
    "name,ontologies,expected",
    [
        ("none", "", False),
        ("one_of_two", ONTOLOGY_A + "\n" + ONTOLOGY_B, True),
    ],
)
def test_is_prerelease_any_ontology(
    tmp_path, test_context_url, name, ontologies, expected
):
    """IS_PRERELEASE is True when any ontology in the binding is a pre-release."""
    ttl_file = tmp_path / "onto.ttl"
    ttl_file.write_text(
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
        "@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
        "@prefix sh-to-code: <https://jpewdev.github.io/shacl2code/schema#> .\n"
        + ontologies
    )
    module_name = f"pymodel_prerelease_{name}"
    shacl2code_generate(
        ["--input", str(ttl_file), "--context", test_context_url],
        ["--version", MODEL_VERSION],
        tmp_path / module_name,
    )

    sys.path.append(str(tmp_path))
    try:
        assert importlib.import_module(module_name).IS_PRERELEASE is expected
    finally:
        sys.path.remove(str(tmp_path))


def test_pre_release_annotations_cases(tmp_path, test_context_url):
    # The number in the comment indicates the precedence of the annotation.
    # 1 is the highest precedence (force by command line option)
    cases = [
        # 2) sh-to-code:isPreRelease
        ("sh-to-code:isPreRelease true .", True),
        ("sh-to-code:isPreRelease false .", False),
        # 3) adms:status (EU SEMIC vocab)
        (
            "adms:status <http://publications.europa.eu/resource/authority/dataset-status/DEVELOP> .",
            True,
        ),
        (
            "adms:status <http://publications.europa.eu/resource/authority/dataset-status/COMPLETED> .",
            False,
        ),
        # 4) adms:status (Original ADMS vocab)
        ("adms:status <http://purl.org/adms/status/UnderDevelopment> .", True),
        ("adms:status <http://purl.org/adms/status/Completed> .", False),
        # 5) bibo:status (Bibliographic Ontology)
        ("bibo:status <http://purl.org/ontology/bibo/status/draft> .", True),
        ("bibo:status <http://purl.org/ontology/bibo/status/published> .", False),
        ("bibo:status <http://purl.org/ontology/bibo/status/legal> .", False),
        # 6) schema:creativeWorkStatus
        ('schema:creativeWorkStatus "Draft" .', True),
        ('schema:creativeWorkStatus "Incomplete" .', True),
        ('schema:creativeWorkStatus "Published" .', False),
        # 7) vs:term_status
        ('vs:term_status "testing" .', True),
        ('vs:term_status "unstable" .', True),
        ('vs:term_status "stable" .', False),
        # 8) owl:versionInfo (pre-release extension)
        ('owl:versionInfo "3.1.0-rc2" .', True),
        ('owl:versionInfo "1.2.1-SNAPSHOT" .', True),
        ('owl:versionInfo "1.0.0.alpha" .', True),
        ('owl:versionInfo "1.0.0" .', False),
        # 9) owl:versionInfo (major version zero)
        ('owl:versionInfo "0.7.1" .', True),
        ('owl:versionInfo "0.0.1" .', True),
        # date-like version must not be mistaken for a semver pre-release
        # suffix (no dotted numeric core precedes the hyphen)
        ('owl:versionInfo "2024-01-15" .', False),
        # Fallback (no annotations or versionInfo at all)
        ('rdfs:comment "A test ontology" .', False),
    ]

    for idx, (annotations, expected) in enumerate(cases):
        ttl_content = f"""
@base <http://example.org/shacl2code-test/> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix sh-to-code: <https://jpewdev.github.io/shacl2code/schema#> .
@prefix adms: <http://www.w3.org/ns/adms#> .
@prefix schema: <http://schema.org/> .
@prefix vs: <http://www.w3.org/2003/06/sw-vocab-status/ns#> .
@prefix bibo: <http://purl.org/ontology/bibo/> .

<http://example.org/shacl2code-test> a owl:Ontology ;
    rdfs:comment "A test ontology" ;
    rdfs:label "shacl2code-test" ;
    {annotations}
"""
        ttl_file = tmp_path / f"case_{idx}.ttl"
        ttl_file.write_text(ttl_content)

        module_name = f"pymodel_case_{idx}"
        output_dir = tmp_path / module_name
        shacl2code_generate(
            [
                "--input",
                str(ttl_file),
                "--context",
                test_context_url,
            ],
            [
                "--version",
                MODEL_VERSION,
            ],
            output_dir,
        )

        sys.path.append(str(tmp_path))
        try:
            m = importlib.import_module(module_name)
            assert (
                m.SHACL2CODE_TEST.is_prerelease is expected
            ), f"Failed for case {idx}: {annotations}"
            assert m.IS_PRERELEASE is expected, f"Failed for case {idx}: {annotations}"
        finally:
            sys.path.remove(str(tmp_path))


def test_pre_release_precedence(tmp_path, test_context_url):
    # Example 1:
    # 2) sh-to-code:isPreRelease false (False)
    # 3) adms:status EU SEMIC DEVELOP (True)
    # Expected: False (sh-to-code has higher precedence)
    ttl_content_1 = """
@base <http://example.org/shacl2code-test/> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix sh-to-code: <https://jpewdev.github.io/shacl2code/schema#> .
@prefix adms: <http://www.w3.org/ns/adms#> .

<http://example.org/shacl2code-test> a owl:Ontology ;
    rdfs:label "shacl2code-test" ;
    sh-to-code:isPreRelease false ;
    adms:status <http://publications.europa.eu/resource/authority/dataset-status/DEVELOP> .
"""
    ttl_file_1 = tmp_path / "prec_1.ttl"
    ttl_file_1.write_text(ttl_content_1)

    module_name_1 = "pymodel_prec_1"
    output_dir_1 = tmp_path / module_name_1
    shacl2code_generate(
        [
            "--input",
            str(ttl_file_1),
            "--context",
            test_context_url,
        ],
        [
            "--version",
            MODEL_VERSION,
        ],
        output_dir_1,
    )

    sys.path.append(str(tmp_path))
    try:
        m = importlib.import_module(module_name_1)
        assert m.SHACL2CODE_TEST.is_prerelease is False
    finally:
        sys.path.remove(str(tmp_path))

    # Example 2:
    # 6) schema:creativeWorkStatus "Published" (False)
    # 7) vs:term_status "testing" (True)
    # Expected: False (creativeWorkStatus has higher precedence)
    ttl_content_2 = """
@base <http://example.org/shacl2code-test/> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix schema: <http://schema.org/> .
@prefix vs: <http://www.w3.org/2003/06/sw-vocab-status/ns#> .

<http://example.org/shacl2code-test> a owl:Ontology ;
    rdfs:label "shacl2code-test" ;
    schema:creativeWorkStatus "Published" ;
    vs:term_status "testing" .
"""
    ttl_file_2 = tmp_path / "prec_2.ttl"
    ttl_file_2.write_text(ttl_content_2)

    module_name_2 = "pymodel_prec_2"
    output_dir_2 = tmp_path / module_name_2
    shacl2code_generate(
        [
            "--input",
            str(ttl_file_2),
            "--context",
            test_context_url,
        ],
        [
            "--version",
            MODEL_VERSION,
        ],
        output_dir_2,
    )

    sys.path.append(str(tmp_path))
    try:
        m = importlib.import_module(module_name_2)
        assert m.SHACL2CODE_TEST.is_prerelease is False
    finally:
        sys.path.remove(str(tmp_path))

    # Example 3:
    # 3) adms:status EU SEMIC DEVELOP (True)
    # 6) schema:creativeWorkStatus "Published" (False)
    # Expected: True (adms:status has higher precedence)
    ttl_content_3 = """
@base <http://example.org/shacl2code-test/> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix adms: <http://www.w3.org/ns/adms#> .
@prefix schema: <http://schema.org/> .

<http://example.org/shacl2code-test> a owl:Ontology ;
    rdfs:label "shacl2code-test" ;
    adms:status <http://publications.europa.eu/resource/authority/dataset-status/DEVELOP> ;
    schema:creativeWorkStatus "Published" .
"""
    ttl_file_3 = tmp_path / "prec_3.ttl"
    ttl_file_3.write_text(ttl_content_3)

    module_name_3 = "pymodel_prec_3"
    output_dir_3 = tmp_path / module_name_3
    shacl2code_generate(
        [
            "--input",
            str(ttl_file_3),
            "--context",
            test_context_url,
        ],
        [
            "--version",
            MODEL_VERSION,
        ],
        output_dir_3,
    )

    sys.path.append(str(tmp_path))
    try:
        m = importlib.import_module(module_name_3)
        assert m.SHACL2CODE_TEST.is_prerelease is True
    finally:
        sys.path.remove(str(tmp_path))

    # Example 4:
    # 4) adms:status Original ADMS status Completed (False)
    # 5) bibo:status draft (True)
    # Expected: False (adms:status has higher precedence)
    ttl_content_4 = """
@base <http://example.org/shacl2code-test/> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix adms: <http://www.w3.org/ns/adms#> .
@prefix bibo: <http://purl.org/ontology/bibo/> .

<http://example.org/shacl2code-test> a owl:Ontology ;
    rdfs:label "shacl2code-test" ;
    adms:status <http://purl.org/adms/status/Completed> ;
    bibo:status <http://purl.org/ontology/bibo/status/draft> .
"""
    ttl_file_4 = tmp_path / "prec_4.ttl"
    ttl_file_4.write_text(ttl_content_4)

    module_name_4 = "pymodel_prec_4"
    output_dir_4 = tmp_path / module_name_4
    shacl2code_generate(
        [
            "--input",
            str(ttl_file_4),
            "--context",
            test_context_url,
        ],
        [
            "--version",
            MODEL_VERSION,
        ],
        output_dir_4,
    )

    sys.path.append(str(tmp_path))
    try:
        m = importlib.import_module(module_name_4)
        assert m.SHACL2CODE_TEST.is_prerelease is False
    finally:
        sys.path.remove(str(tmp_path))

    # Example 5:
    # 5) bibo:status published (False)
    # 6) schema:creativeWorkStatus Draft (True)
    # Expected: False (bibo:status has higher precedence)
    ttl_content_5 = """
@base <http://example.org/shacl2code-test/> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix schema: <http://schema.org/> .
@prefix bibo: <http://purl.org/ontology/bibo/> .

<http://example.org/shacl2code-test> a owl:Ontology ;
    rdfs:label "shacl2code-test" ;
    bibo:status <http://purl.org/ontology/bibo/status/published> ;
    schema:creativeWorkStatus "Draft" .
"""
    ttl_file_5 = tmp_path / "prec_5.ttl"
    ttl_file_5.write_text(ttl_content_5)

    module_name_5 = "pymodel_prec_5"
    output_dir_5 = tmp_path / module_name_5
    shacl2code_generate(
        [
            "--input",
            str(ttl_file_5),
            "--context",
            test_context_url,
        ],
        [
            "--version",
            MODEL_VERSION,
        ],
        output_dir_5,
    )

    sys.path.append(str(tmp_path))
    try:
        m = importlib.import_module(module_name_5)
        assert m.SHACL2CODE_TEST.is_prerelease is False
    finally:
        sys.path.remove(str(tmp_path))


def test_pre_release_multi_valued_annotations(tmp_path, test_context_url):
    # Each of these predicates can legally repeat.
    # A stable-looking value listed first must not hide
    # a pre-release-indicating value listed after it.
    cases = [
        # owl:versionInfo: first value stable, second is a semver
        # pre-release extension.
        (
            """
owl:versionInfo "1.0.0" ;
owl:versionInfo "2.0.0-beta" .
""",
            True,
        ),
        # adms:status (EU SEMIC vocab): first value stable, second under
        # development.
        (
            """
adms:status <http://publications.europa.eu/resource/authority/dataset-status/COMPLETED> ;
adms:status <http://publications.europa.eu/resource/authority/dataset-status/DEVELOP> .
""",
            True,
        ),
        # schema:creativeWorkStatus: first value stable, second draft.
        (
            """
schema:creativeWorkStatus "Published" ;
schema:creativeWorkStatus "Draft" .
""",
            True,
        ),
        # vs:term_status: first value stable, second testing.
        (
            """
vs:term_status "stable" ;
vs:term_status "testing" .
""",
            True,
        ),
        # bibo:status: first value published, second draft.
        (
            """
bibo:status <http://purl.org/ontology/bibo/status/published> ;
bibo:status <http://purl.org/ontology/bibo/status/draft> .
""",
            True,
        ),
    ]

    for idx, (annotations, expected) in enumerate(cases):
        ttl_content = f"""
@base <http://example.org/shacl2code-test/> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix adms: <http://www.w3.org/ns/adms#> .
@prefix schema: <http://schema.org/> .
@prefix vs: <http://www.w3.org/2003/06/sw-vocab-status/ns#> .
@prefix bibo: <http://purl.org/ontology/bibo/> .

<http://example.org/shacl2code-test> a owl:Ontology ;
    rdfs:label "shacl2code-test" ;
    {annotations}
"""
        ttl_file = tmp_path / f"multi_{idx}.ttl"
        ttl_file.write_text(ttl_content)

        module_name = f"pymodel_multi_{idx}"
        output_dir = tmp_path / module_name
        shacl2code_generate(
            [
                "--input",
                str(ttl_file),
                "--context",
                test_context_url,
            ],
            [
                "--version",
                MODEL_VERSION,
            ],
            output_dir,
        )

        sys.path.append(str(tmp_path))
        try:
            m = importlib.import_module(module_name)
            assert (
                m.SHACL2CODE_TEST.is_prerelease is expected
            ), f"Failed for case {idx}: {annotations}"
        finally:
            sys.path.remove(str(tmp_path))
