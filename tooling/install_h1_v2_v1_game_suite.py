#!/usr/bin/env python3
"""Install the six non-Mission V1 games and their resources on a copied V2 NAND."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import struct
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SDK_ROOT = next(
    (path for path in (ROOT / "h1-bda-sdk", ROOT / "sdk") if path.is_dir()),
    ROOT / "h1-bda-sdk",
)
if str(SDK_ROOT) not in sys.path:
    sys.path.insert(0, str(SDK_ROOT))

from h1_bda.header import (  # noqa: E402
    HeaderFields,
    decode_header,
    encode_header,
    read_c_string,
)
from h1_bda.validate import validate_bda  # noqa: E402

from add_h1_v1_game_assets_to_nand import (  # noqa: E402
    FatEntry,
    FatTree,
    LogicalVolume,
    default_ecc_helper,
    lfn_entries,
    read_v1_file,
    short_entry,
)
from h1_ftl import RAW_ERASE_BLOCK_SIZE  # noqa: E402
from verify_h1_v2_game_compat_coverage import build_report  # noqa: E402


PAYLOAD_OFFSET = 0x785C
V1_ENTRY_VA = 0x83C00020
COMPATIBILITY_BASE = 0x83E00000
SAFE_WRAPPER_SHA256 = "154B601539E1B865A08D658B2C2038093C5BCA4E1C34935183977B5008E93C2C"
OLD_EXTERNAL_PATH = b"A:\\V1GAME.BIN"
OLD_GAME_SIZE = 0x79374
OLD_SIZE_SEQUENCE = struct.pack("<II", 0x3C010007, 0x34339374)
OLD_CACHE_END = 0x83C793A0
OLD_CACHE_SEQUENCE = struct.pack("<II", 0x3C0183C7, 0x342293A0)


@dataclass(frozen=True)
class GameSpec:
    name: str
    payload_name: str
    resources: tuple[str, ...]

    @property
    def guest_payload_path(self) -> str:
        return "A:\\" + self.payload_name


GAMES = (
    GameSpec("中国象棋", "CHESS1.BIN", ("cheRes.lib", "CheSnd.lib")),
    GameSpec("俄罗斯", "TETRIS.BIN", ("els.lib", "elssound.lib")),
    GameSpec("宠物泡泡", "PETPOP.BIN", ("popo.lib", "posnd.lib")),
    GameSpec("猫狗大战", "CATDOG.BIN", ("dvc.lib", "dvcsnd.lib")),
    GameSpec(
        "雷霆战机",
        "FLYJET.BIN",
        (
            "flydata.lib",
            "flydata1.lib",
            "flydata2.lib",
            "flydata3.lib",
            "flydata4.lib",
            "FlySound.lib",
        ),
    ),
    GameSpec("黑白子", "BWGAME.BIN", ("black.lib", "blacksound.lib")),
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def sha256_file(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(16 * 1024 * 1024):
            value.update(chunk)
    return value.hexdigest().upper()


def hash_region(path: Path, offset: int, size: int | None = None) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        stream.seek(offset)
        remaining = size
        while remaining is None or remaining > 0:
            count = 16 * 1024 * 1024 if remaining is None else min(remaining, 16 * 1024 * 1024)
            chunk = stream.read(count)
            if not chunk:
                break
            value.update(chunk)
            if remaining is not None:
                remaining -= len(chunk)
        if remaining not in (None, 0):
            raise IOError(f"short region read from {path.name}")
    return value.hexdigest().upper()


def _replace_once(data: bytes, old: bytes, new: bytes, label: str) -> bytes:
    count = data.count(old)
    if count != 1:
        raise ValueError(f"safe wrapper must contain one {label}, found {count}")
    return data.replace(old, new, 1)


def size_sequence(size: int) -> bytes:
    if not 0 < size < COMPATIBILITY_BASE - V1_ENTRY_VA:
        raise ValueError("V1 game payload size exceeds the compatibility arena")
    return struct.pack(
        "<II",
        0x3C010000 | ((size >> 16) & 0xFFFF),
        0x34330000 | (size & 0xFFFF),
    )


def cache_sequence(size: int) -> bytes:
    end = (V1_ENTRY_VA + size + 15) & ~15
    return struct.pack(
        "<II",
        0x3C010000 | ((end >> 16) & 0xFFFF),
        0x34220000 | (end & 0xFFFF),
    )


def patch_external_payload(template: bytes, guest_path: str, game_size: int) -> bytes:
    encoded_path = guest_path.encode("ascii")
    if len(encoded_path) != len(OLD_EXTERNAL_PATH):
        raise ValueError(
            f"external path must be exactly {len(OLD_EXTERNAL_PATH)} ASCII bytes"
        )
    patched = _replace_once(template, OLD_EXTERNAL_PATH, encoded_path, "external path")
    patched = _replace_once(
        patched,
        OLD_SIZE_SEQUENCE,
        size_sequence(game_size),
        "compiled game-size sequence",
    )
    patched = _replace_once(
        patched,
        OLD_CACHE_SEQUENCE,
        cache_sequence(game_size),
        "compiled cache-end sequence",
    )
    return patched


def build_wrapper(
    source_bda: bytes,
    safe_wrapper: bytes,
    guest_path: str,
    output: Path,
) -> dict[str, object]:
    source_header = decode_header(source_bda)
    source_words = struct.unpack_from("<11I", source_header)
    source_payload_offset = source_words[5]
    resource_offset = source_words[6]
    if source_payload_offset != PAYLOAD_OFFSET or not 0x88 <= resource_offset <= PAYLOAD_OFFSET:
        raise ValueError("V1 game does not use the shared 0x785C payload layout")
    game_payload = source_bda[source_payload_offset:]
    if V1_ENTRY_VA + len(game_payload) > COMPATIBILITY_BASE:
        raise ValueError("V1 game payload overlaps the compatibility-table arena")

    wrapper_header = decode_header(safe_wrapper)
    wrapper_payload_offset = int.from_bytes(wrapper_header[0x14:0x18], "little")
    if wrapper_payload_offset != PAYLOAD_OFFSET:
        raise ValueError("safe wrapper does not use the expected payload offset")
    wrapper_payload = patch_external_payload(
        safe_wrapper[wrapper_payload_offset:], guest_path, len(game_payload)
    )
    total_size = PAYLOAD_OFFSET + len(wrapper_payload)
    padding = (-total_size) & 3
    fields = HeaderFields(
        category=source_words[3],
        file_size_minus_4=total_size + padding - 4,
        payload_offset=PAYLOAD_OFFSET,
        resource_offset=resource_offset,
        resource_sizes=tuple(source_words[7:11]),
        version=source_words[2],
    )
    header = encode_header(
        fields,
        title=read_c_string(source_header[0x2C:0x3C]),
        build_time=read_c_string(source_header[0x3C:0x50]),
        description="H1 V2 V1 compat",
    )
    resources = source_bda[resource_offset:PAYLOAD_OFFSET]
    if len(header) + len(resources) != PAYLOAD_OFFSET:
        raise ValueError("V1 resource envelope does not end at 0x785C")
    wrapper = header + resources + wrapper_payload + bytes(padding)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(wrapper)
    validation = validate_bda(output)
    if not validation["ok"]:
        output.unlink(missing_ok=True)
        raise ValueError("generated wrapper failed validation: " + "; ".join(validation["errors"]))
    return {
        "bytes": len(wrapper),
        "sha256": sha256_bytes(wrapper),
        "payload_bytes": len(game_payload),
        "payload_sha256": sha256_bytes(game_payload),
        "guest_payload_path": guest_path,
    }


def short_ascii(name: str) -> bytes:
    stem, suffix = name.split(".", 1)
    if not 1 <= len(stem) <= 8 or not 1 <= len(suffix) <= 3:
        raise ValueError(f"not an 8.3 filename: {name}")
    return (stem.upper().ljust(8) + suffix.upper().ljust(3)).encode("ascii")


def add_file(
    tree: FatTree,
    free_clusters: list[int],
    parent_cluster: int | None,
    long_name: str | None,
    short_raw: bytes,
    payload: bytes,
) -> list[int]:
    count = max(1, (len(payload) + tree.cluster_size - 1) // tree.cluster_size)
    chain = tree.allocate_chain(free_clusters, count)
    entries = lfn_entries(long_name, short_raw) if long_name else []
    entries.append(short_entry(short_raw, 0x20, chain[0], len(payload)))
    tree.put_entries(parent_cluster, entries)
    tree.write_chain(chain, payload)
    return chain


def install_suite(
    template: Path,
    output: Path,
    v1_image: Path,
    wrapper_template: Path,
    manifest_path: Path,
    scan_start_block: int,
    scan_end_block: int,
    v1_scan_start_block: int,
    ecc_helper: Path | None,
) -> dict[str, object]:
    if output.exists():
        raise FileExistsError(f"refusing to overwrite existing output: {output}")
    safe_wrapper = wrapper_template.read_bytes()
    wrapper_sha = sha256_bytes(safe_wrapper)
    if wrapper_sha != SAFE_WRAPPER_SHA256:
        raise ValueError(
            f"wrapper template is not the verified stage-arena build: {wrapper_sha}"
        )

    source_games: dict[str, tuple[bytes, FatEntry]] = {}
    resource_files: dict[str, tuple[bytes, FatEntry]] = {}
    for spec in GAMES:
        source_games[spec.name] = read_v1_file(
            v1_image, f"应用\\程序\\{spec.name}.bda", v1_scan_start_block
        )
        for resource in spec.resources:
            if resource not in resource_files:
                resource_files[resource] = read_v1_file(
                    v1_image,
                    f"应用\\数据\\游戏\\{resource}",
                    v1_scan_start_block,
                )

    with tempfile.TemporaryDirectory(prefix="h1-v2-v1-suite-") as temporary:
        stage = Path(temporary)
        source_paths = []
        wrappers: dict[str, tuple[bytes, dict[str, object]]] = {}
        for spec in GAMES:
            source_data, _ = source_games[spec.name]
            source_path = stage / f"{spec.name}.bda"
            source_path.write_bytes(source_data)
            source_paths.append(source_path)
            wrapper_path = stage / "wrappers" / f"{spec.name}.bda"
            wrapper_report = build_wrapper(
                source_data, safe_wrapper, spec.guest_payload_path, wrapper_path
            )
            wrappers[spec.name] = (wrapper_path.read_bytes(), wrapper_report)
        coverage = build_report(source_paths)
        if coverage["unmapped"]:
            raise ValueError(f"compatibility coverage has {len(coverage['unmapped'])} unmapped services")

        template_prefix = hash_region(template, 0, scan_start_block * RAW_ERASE_BLOCK_SIZE)
        b_offset = scan_end_block * RAW_ERASE_BLOCK_SIZE
        template_b = hash_region(template, b_offset)
        shutil.copyfile(template, output)
        expected: dict[str, bytes] = {}
        chains: dict[str, dict[str, int]] = {}
        volume = LogicalVolume(
            output,
            scan_start_block,
            writable=True,
            scan_end_block=scan_end_block,
        )
        try:
            tree = FatTree(volume)
            free = tree.free_clusters()
            free_before = len(free)
            program_cluster = tree.resolve("应用\\程序").first_cluster
            game_cluster = tree.resolve("应用\\数据\\游戏").first_cluster

            for spec in GAMES:
                source_data, source_entry = source_games[spec.name]
                game_payload = source_data[PAYLOAD_OFFSET:]
                payload_path = spec.payload_name
                try:
                    tree.resolve(payload_path)
                    raise FileExistsError(payload_path)
                except FileNotFoundError:
                    pass
                chain = add_file(
                    tree, free, None, None, short_ascii(payload_path), game_payload
                )
                expected[payload_path] = game_payload
                chains[payload_path] = {"first": chain[0], "clusters": len(chain)}

                wrapper_name = f"{spec.name}.bda"
                wrapper_path = f"应用\\程序\\{wrapper_name}"
                try:
                    tree.resolve(wrapper_path)
                    raise FileExistsError(wrapper_path)
                except FileNotFoundError:
                    pass
                wrapper_data = wrappers[spec.name][0]
                chain = add_file(
                    tree,
                    free,
                    program_cluster,
                    source_entry.long_name or wrapper_name,
                    source_entry.short_raw,
                    wrapper_data,
                )
                expected[wrapper_path] = wrapper_data
                chains[wrapper_path] = {"first": chain[0], "clusters": len(chain)}

            for resource, (payload, source_entry) in resource_files.items():
                target = f"应用\\数据\\游戏\\{resource}"
                try:
                    tree.resolve(target)
                    raise FileExistsError(target)
                except FileNotFoundError:
                    pass
                chain = add_file(
                    tree,
                    free,
                    game_cluster,
                    source_entry.long_name or resource,
                    source_entry.short_raw,
                    payload,
                )
                expected[target] = payload
                chains[target] = {"first": chain[0], "clusters": len(chain)}

            tree.write_fat()
            sequences = [record.sequence or 0 for record in volume.result.mapping.values()]
            sequence = ((max(sequences) if sequences else 0) + 1) & 0xFFFF or 1
            write_report = volume.flush(ecc_helper, sequence)
            free_after = len(free)
        except Exception:
            volume.close()
            output.unlink(missing_ok=True)
            raise

        checked = LogicalVolume(
            output,
            scan_start_block,
            writable=False,
            scan_end_block=scan_end_block,
        )
        try:
            checked_tree = FatTree(checked)
            readback = {}
            for path, wanted in expected.items():
                entry = checked_tree.resolve(path)
                observed = checked_tree.read_file(entry)
                if observed != wanted:
                    raise IOError(f"readback mismatch for {path}")
                readback[path] = {
                    "bytes": len(observed),
                    "sha256": sha256_bytes(observed),
                    "first_cluster": entry.first_cluster,
                }
            mapped_after = len(checked.result.mapping)
        finally:
            checked.close()

    if hash_region(output, 0, scan_start_block * RAW_ERASE_BLOCK_SIZE) != template_prefix:
        output.unlink(missing_ok=True)
        raise IOError("boot/firmware prefix changed while adding A-volume files")
    output_b = hash_region(output, b_offset)
    if output_b != template_b:
        output.unlink(missing_ok=True)
        raise IOError("B partition changed while adding A-volume files")

    report = {
        "format": "h1-v2-v1-game-suite-v1",
        "template_name": template.name,
        "template_sha256": sha256_file(template),
        "output_name": output.name,
        "output_bytes": output.stat().st_size,
        "output_sha256": sha256_file(output),
        "v1_image_name": v1_image.name,
        "v1_image_sha256": sha256_file(v1_image),
        "safe_wrapper_sha256": wrapper_sha,
        "scan_window": {
            "start_block": scan_start_block,
            "end_block_exclusive": scan_end_block,
        },
        "coverage": {
            "games": len(coverage["games"]),
            "unique_services": coverage["unique_services"],
            "unmapped": len(coverage["unmapped"]),
            "action_counts": coverage["action_counts"],
        },
        "games": [
            {
                "name": spec.name,
                **wrappers[spec.name][1],
                "resources": list(spec.resources),
            }
            for spec in GAMES
        ],
        "installed_files": readback,
        "chains": chains,
        "fat_free_clusters_before": free_before,
        "fat_free_clusters_after": free_after,
        "ftl_mapped_logical_units_after": mapped_after,
        "write": write_report,
        "boot_prefix_sha256": template_prefix,
        "b_partition_sha256": output_b,
        "mission_install_preserved": True,
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, required=True)
    parser.add_argument("--v1-image", type=Path, required=True)
    parser.add_argument("--wrapper-template", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--scan-start-block", type=lambda value: int(value, 0), default=0x40)
    parser.add_argument("--scan-end-block", type=lambda value: int(value, 0), default=0x6F4)
    parser.add_argument("--v1-scan-start-block", type=lambda value: int(value, 0), default=0x40)
    parser.add_argument("--ecc-helper", type=Path, default=default_ecc_helper())
    parser.add_argument("--python-ecc", action="store_true")
    args = parser.parse_args()
    report = install_suite(
        args.template.resolve(strict=True),
        args.output.resolve(),
        args.v1_image.resolve(strict=True),
        args.wrapper_template.resolve(strict=True),
        args.manifest.resolve(),
        args.scan_start_block,
        args.scan_end_block,
        args.v1_scan_start_block,
        None if args.python_ecc else args.ecc_helper.resolve(strict=True),
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
