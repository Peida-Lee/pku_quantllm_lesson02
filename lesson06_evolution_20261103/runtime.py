"""Resource controls and small, atomic project-local I/O helpers."""
import ctypes
import hashlib
import json
import math
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent


def now():
    return datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()


def clean(value):
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if hasattr(value, 'item'):
        return clean(value.item())
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.writing')
    temporary.write_text(json.dumps(clean(value), ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
    temporary.replace(path)


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def reserve_performance_cores():
    """Exclude both logical siblings of two actual performance cores."""
    import psutil
    info = {'platform': os.name, 'numeric_threads': 1, 'candidate_workers': 4}
    if os.name == 'nt':
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        needed = ctypes.c_ulong()
        kernel.GetSystemCpuSetInformation(None, 0, ctypes.byref(needed), None, 0)
        buffer = ctypes.create_string_buffer(needed.value)
        if not kernel.GetSystemCpuSetInformation(buffer, needed.value, ctypes.byref(needed), None, 0):
            raise ctypes.WinError(ctypes.get_last_error())
        records, position = [], 0
        while position + 8 <= needed.value:
            size = int.from_bytes(buffer.raw[position:position + 4], 'little')
            kind = int.from_bytes(buffer.raw[position + 4:position + 8], 'little')
            if not size:
                break
            if kind == 0 and size >= 24:
                raw = buffer.raw
                records.append({'logical': raw[position + 14], 'core': raw[position + 15],
                                'efficiency': raw[position + 18],
                                'group': int.from_bytes(raw[position + 12:position + 14], 'little')})
            position += size
        group = [r for r in records if r['group'] == 0]
        top = max(r['efficiency'] for r in group)
        fast = [r for r in group if r['efficiency'] == top]
        counts = {r['core']: sum(s['core'] == r['core'] for s in fast) for r in fast}
        cores = sorted(counts, key=lambda c: (-counts[c], c))[:2]
        reserved = [r['logical'] for r in group if r['core'] in cores]
        if len(cores) != 2 or len(reserved) < 4:
            raise RuntimeError('Cannot verify two reserved SMT performance cores')
        allowed = [r['logical'] for r in group if r['logical'] not in reserved]
        psutil.Process().cpu_affinity(allowed)
        actual = psutil.Process().cpu_affinity()
        if set(actual) & set(reserved):
            raise RuntimeError('Affinity does not exclude the reserved cores')
        info.update(cpu_sets=group, reserved_logical_processors=reserved, allowed_logical_processors=actual)
    else:
        available = psutil.Process().cpu_affinity()
        if len(available) > 4:
            psutil.Process().cpu_affinity(available[4:])
        info['allowed_logical_processors'] = psutil.Process().cpu_affinity()
    return info


def detect_resources():
    """Run the installed skill; tolerate the known Windows swap-counter failure."""
    import importlib.util
    import psutil
    script = Path('C:/Users/Puida/.codex/skills/get-available-resources/scripts/detect_resources.py')
    spec = importlib.util.spec_from_file_location('resource_skill', script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    failures = []
    original = module.get_memory_info

    def memory():
        try:
            return original()
        except RuntimeError as exc:
            failures.append(str(exc))
            value = psutil.virtual_memory()
            return {'total_gb': value.total / 2**30, 'available_gb': value.available / 2**30,
                    'percent_used': value.percent, 'swap_total_gb': None, 'swap_available_gb': None}
    module.get_memory_info = memory
    result = module.detect_all_resources(str(ROOT / 'resources.json'))
    result['observed_at_beijing'] = now()
    result['partial_measurement_errors'] = failures
    result['task_policy'] = reserve_performance_cores()
    save(ROOT / 'resources.json', result)
    return result


if __name__ == '__main__':
    data = detect_resources()
    print(json.dumps(clean(data), ensure_ascii=False, indent=2))
