"""Generate frozen English pivot inputs from source text using local Argos weights."""

from functools import partial
from hashlib import sha256
import json
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from experiments.multilingual_event_evaluation import timed


def _verify_archive(archive, expected):
    checksum = sha256()
    with archive.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    if checksum.hexdigest() != expected:
        raise ValueError(f"translation archive checksum changed: {archive}")


def _unpack(archive, root, directory):
    with ZipFile(archive) as bundle:
        metadata = json.loads(bundle.read(f"{root}/metadata.json"))
        for member in bundle.namelist():
            parent, _, name = member.rpartition("/")
            if (parent == f"{root}/model" and name not in {"", ".", ".."}
                    or member == f"{root}/sentencepiece.model"):
                target = directory / ("model" if parent.endswith("/model") else "") / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(member) as source, target.open("wb") as output:
                    copyfileobj(source, output)
    return metadata.get("target_prefix", "")


def _dependencies(settings):
    import ctranslate2
    import sentencepiece

    if (ctranslate2.__version__ != settings["ctranslate2"]
            or sentencepiece.__version__ != settings["sentencepiece"]):
        raise ValueError("install the CTranslate2 and SentencePiece versions in the frozen manifest")
    return ctranslate2, sentencepiece


def _generate(translator, tokenizer, texts, settings, prefix):
    pieces = tokenizer.encode(texts, out_type=str)
    results = translator.translate_batch(
        pieces, target_prefix=[[prefix] for _ in pieces] if prefix else None,
        beam_size=settings["beam_size"], max_batch_size=settings["max_batch_size"],
        length_penalty=0.2, replace_unknowns=True,
    )
    hypotheses = [result.hypotheses[0] for result in results]
    # The released target vocabulary may retain the SentencePiece space marker.
    return [text.replace("▁", " ").strip() for text in tokenizer.decode([
        tokens[1:] if prefix and tokens[:1] == [prefix] else tokens for tokens in hypotheses
    ])]


def translate(protocol, source_texts, model_directory: Path):
    """Read one immutable package per language. No gold data enters inference."""
    costs = {}
    settings = protocol["translation"]
    ctranslate2, sentencepiece = timed(costs, "translation_runtime_import", _dependencies, settings)
    outputs = {}
    archive_bytes = {}
    for language in protocol["target_languages"]:
        metadata = protocol["models"][language]
        archive = model_directory / f"{language}.argosmodel"
        archive_bytes[language] = archive.stat().st_size
        timed(costs, "translation_archive_verify", _verify_archive, archive, metadata["sha256"])
        with TemporaryDirectory() as folder:
            root = Path(folder)
            prefix = timed(costs, "translation_archive_extract", _unpack, archive, metadata["root"], root)
            load = partial(ctranslate2.Translator, device="cpu", compute_type=settings["compute_type"],
                           inter_threads=1, intra_threads=settings["intra_threads"])
            translator = timed(costs, "translation_model_load", load, str(root / "model"))
            tokenizer = timed(costs, "translation_model_load", sentencepiece.SentencePieceProcessor,
                              str(root / "sentencepiece.model"))
            texts = sorted(source_texts[language])
            english = timed(costs, "translation_generate", _generate, translator, tokenizer, texts, settings, prefix)
            outputs[language] = dict(zip(texts, english, strict=True))
            del translator
    return outputs, costs, archive_bytes
