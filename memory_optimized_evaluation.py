#!/usr/bin/env python
"""
Memory-Optimized Scene Flow Evaluation

Streaming re-implementation of ``evaluation.evaluate_submission_sceneflow``.

The reference evaluator loads every submission, ground-truth and map file
completely (~13 GB for scene flow) and then builds full-size float64
temporaries on top (several tens of GB). This module never holds a full
array. Instead it:

* opens all HDF5 datasets lazily and reads them in row chunks
  (``SPRING_EVAL_CHUNK_FRAMES`` subsampled frames per chunk, default 40;
  each of the 10 full-resolution hero frames is one chunk),
* computes D1, D2 and flow errors once per chunk and feeds them into all
  four metric groups (D1, D2, Fl, SF) in a single pass,
* reduces every metric to integer counts / float sums per region, which are
  combined at the end. All ratio and WAUC metrics are bit-identical to the
  reference; mean errors (Abs, EPE) differ only by float summation order,
* writes the hero-frame images as soon as their chunk is processed.

Peak memory is therefore bounded by the chunk size, not by the dataset size.
"""

import os
import time
import warnings
from pprint import pprint

import h5py
import numpy as np
import matplotlib.pyplot as plt

from springeval.management.commands import flow_plot
from springeval.management.commands.evaluation import (
    test_seq,
    HERO_FRAMES,
    HERO_FRAMES_SCALING_FLOW,
    HERO_FRAMES_SCALING_DISP,
    geterrorimage,
)

try:
    import resource  # Linux / macOS only
except ImportError:  # pragma: no cover
    resource = None
try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None


# Environment variables
EVAL_DIR = os.environ["SPRING_EVALDIR"]
FILE_GT_DISP1 = os.path.join(EVAL_DIR, "eval_disp1.hdf5")
FILE_GT_DISP2 = os.path.join(EVAL_DIR, "eval_disp2.hdf5")
FILE_GT_FLOW = os.path.join(EVAL_DIR, "eval_flow.hdf5")
FILE_DETAILMAP_DISP1 = os.path.join(EVAL_DIR, "eval_detailmap_disp1.hdf5")
FILE_DETAILMAP_DISP2 = os.path.join(EVAL_DIR, "eval_detailmap_disp2.hdf5")
FILE_DETAILMAP_FLOW = os.path.join(EVAL_DIR, "eval_detailmap_flow.hdf5")
FILE_MATCHMAP_DISP1 = os.path.join(EVAL_DIR, "eval_matchmap_disp1.hdf5")
FILE_MATCHMAP_DISP2 = os.path.join(EVAL_DIR, "eval_matchmap_disp2.hdf5")
FILE_MATCHMAP_FLOW = os.path.join(EVAL_DIR, "eval_matchmap_flow.hdf5")
FILE_RIGIDMAP = os.path.join(EVAL_DIR, "eval_rigidmap.hdf5")
FILE_SKYMAP = os.path.join(EVAL_DIR, "eval_skymap.hdf5")

# Data layout (same constants as evaluation.py). The evaluation arrays hold
# NUM_REDUCED_FRAMES subsampled frames of REDUCED_SIZE pixels, followed by
# NUM_HERO full-resolution hero frames:
#   3950 * 51839 + 10 * 1920 * 1080 = 225500050 rows.
# The disp1 submission holds one subsampled frame per (sequence, camera, frame)
# followed by the same 10 hero frames:
#   2000 * 51839 + 10 * 1920 * 1080 = 124414000 rows.
REDUCED_SIZE = 51840 - 1
HERO_H, HERO_W = 1080, 1920
NUM_HERO = 10
NUM_REDUCED_FRAMES = 3960 - NUM_HERO

DEFAULT_CHUNK_FRAMES = int(os.environ.get("SPRING_EVAL_CHUNK_FRAMES", "40"))
# Per-file HDF5 chunk cache, so that compressed HDF5 chunks that straddle two
# of our read windows are decompressed only once.
H5_CACHE_BYTES = 16 * 1024 ** 2

# WAUC thresholds of evaluation.getWAUC: delta_i = i / 20, i = 1..100
WAUC_THRESHOLDS = np.array([i / 20.0 for i in range(1, 101)])

SUBNAMES_D = ["total", "lowdetail", "highdetail", "notsky", "sky", "matched", "unmatched", "s0_10", "s10_40", "s40"]
SUBNAMES_FL = ["total", "lowdetail", "highdetail", "rigid", "nonrigid", "matched", "unmatched", "notsky", "sky", "s0_10", "s10_40", "s40"]


# --------------------------------------------------------------------------
# Memory reporting
# --------------------------------------------------------------------------

def _rss_gb():
    if psutil is None:
        return float("nan")
    return psutil.Process().memory_info().rss / 1024 ** 3


def _peak_rss_gb():
    if resource is not None:
        # ru_maxrss is in KiB on Linux
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024 ** 2
    if psutil is not None and hasattr(psutil.Process().memory_info(), "peak_wset"):
        return psutil.Process().memory_info().peak_wset / 1024 ** 3
    return float("nan")


def check_memory():
    """Print current/peak memory of this process and system memory; returns available GB."""
    msg = f"Process RSS: {_rss_gb():.2f} GB (peak {_peak_rss_gb():.2f} GB)"
    available = float("nan")
    if psutil is not None:
        vm = psutil.virtual_memory()
        available = vm.available / 1024 ** 3
        msg += f" | System: {vm.percent:.1f}% used, {available:.1f} GB available"
    print(msg, flush=True)
    return available


# --------------------------------------------------------------------------
# Layout helpers
# --------------------------------------------------------------------------

def _hero_len():
    return HERO_H * HERO_W


def _hero_start():
    return REDUCED_SIZE * NUM_REDUCED_FRAMES


def _eval_len():
    return _hero_start() + NUM_HERO * _hero_len()


def _disp1_num_frames():
    return 2 * sum(count for _, count in test_seq)


def _disp1_len():
    return _disp1_num_frames() * REDUCED_SIZE + NUM_HERO * _hero_len()


def _disp1_source_frames():
    """For each subsampled frame of the evaluation layout, the index of the
    disp1-submission frame it is taken from (mirrors evaluation.convertdisp1)."""
    src_index = {}
    j = 0
    for seq, count in test_seq:
        for cam in ["left", "right"]:
            for fr in range(1, count + 1):
                src_index[(seq, cam, fr)] = j
                j += 1

    sources = []
    for seq, count in test_seq:
        for cam in ["left", "right"]:
            for fr in range(1, count):
                if (seq, "FW", cam, fr) not in HERO_FRAMES:
                    sources.append(src_index[(seq, cam, fr)])
            for fr in reversed(range(2, count + 1)):
                if (seq, "BW", cam, fr) not in HERO_FRAMES:
                    sources.append(src_index[(seq, cam, fr)])

    if len(sources) != NUM_REDUCED_FRAMES:
        raise RuntimeError(f"disp1 frame mapping has {len(sources)} frames, expected {NUM_REDUCED_FRAMES}")
    return sources


def _chunk_plan(chunk_frames):
    """List of (start_row, end_row, hero_index or None) covering the evaluation arrays."""
    plan = []
    for f0 in range(0, NUM_REDUCED_FRAMES, chunk_frames):
        f1 = min(f0 + chunk_frames, NUM_REDUCED_FRAMES)
        plan.append((f0 * REDUCED_SIZE, f1 * REDUCED_SIZE, None))
    for h in range(NUM_HERO):
        start = _hero_start() + h * _hero_len()
        plan.append((start, start + _hero_len(), h))
    return plan


def _read_frames(dset, frame_ids, frame_len):
    """Read frames (each frame_len rows) from a dataset in the given order,
    with one HDF5 read per contiguous run of frame indices."""
    unique = sorted(set(frame_ids))
    frames = {}
    run_start = prev = unique[0]
    for j in unique[1:] + [None]:
        if j is not None and j == prev + 1:
            prev = j
            continue
        block = dset[run_start * frame_len:(prev + 1) * frame_len]
        for k in range(run_start, prev + 1):
            off = (k - run_start) * frame_len
            frames[k] = block[off:off + frame_len]
        if j is not None:
            run_start = prev = j
    return np.concatenate([frames[j] for j in frame_ids])


# --------------------------------------------------------------------------
# Input access
# --------------------------------------------------------------------------

def _open_dataset(path, preferred_key):
    f = h5py.File(path, "r", rdcc_nbytes=H5_CACHE_BYTES, rdcc_nslots=10007)
    if preferred_key in f:
        return f, f[preferred_key]
    keys = list(f.keys())
    if len(keys) == 1:
        return f, f[keys[0]]
    f.close()
    raise IOError(f"File {path} has no '{preferred_key}' dataset (keys: {keys})")


class _Inputs:
    """Lazily opened submission / ground truth / map datasets, read per chunk."""

    GT_FILES = {
        "gt_d1": FILE_GT_DISP1,
        "gt_d2": FILE_GT_DISP2,
        "gt_fl": FILE_GT_FLOW,
        "det_d1": FILE_DETAILMAP_DISP1,
        "det_d2": FILE_DETAILMAP_DISP2,
        "det_fl": FILE_DETAILMAP_FLOW,
        "mat_d1": FILE_MATCHMAP_DISP1,
        "mat_d2": FILE_MATCHMAP_DISP2,
        "mat_fl": FILE_MATCHMAP_FLOW,
        "rigid": FILE_RIGIDMAP,
        "sky": FILE_SKYMAP,
    }

    def __init__(self, d1_file, d2_file, fl_file):
        self._files = []
        self.ds = {}
        try:
            for name, path, key in [("d1", d1_file, "disparity"), ("d2", d2_file, "disparity"), ("fl", fl_file, "flow")]:
                self._add(name, path, key)
            for name, path in self.GT_FILES.items():
                self._add(name, path, "flow")
        except Exception:
            self.close()
            raise
        self._validate()
        self.d1_sources = _disp1_source_frames()

    def _add(self, name, path, key):
        f, d = _open_dataset(path, key)
        self._files.append(f)
        self.ds[name] = d

    def _validate(self):
        n = _eval_len()
        if self.ds["d1"].shape != (_disp1_len(),):
            raise ValueError("D1 submission has wrong shape!")
        if self.ds["d2"].shape != (n,):
            raise ValueError("D2 submission has wrong shape!")
        if self.ds["fl"].shape != (n, 2):
            raise ValueError("Flow submission has wrong shape!")
        for name in self.GT_FILES:
            if self.ds[name].shape[0] != n:
                raise ValueError(f"Ground truth '{name}' has {self.ds[name].shape[0]} rows, expected {n}")

    def close(self):
        for f in self._files:
            try:
                f.close()
            except Exception:
                pass
        self._files = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def read(self, start, end, hero):
        """Read one chunk. Returns (data dict, number of non-finite submission values)."""
        ds = self.ds
        if hero is None:
            f0, f1 = start // REDUCED_SIZE, end // REDUCED_SIZE
            d1 = _read_frames(ds["d1"], self.d1_sources[f0:f1], REDUCED_SIZE)
        else:
            off = _disp1_num_frames() * REDUCED_SIZE + hero * _hero_len()
            d1 = ds["d1"][off:off + _hero_len()]
        d2 = ds["d2"][start:end]
        fl = ds["fl"][start:end]

        nonfinite = 0
        for a in (d1, d2, fl):
            nonfinite += a.size - np.count_nonzero(np.isfinite(a))
            np.nan_to_num(a, copy=False)
        # evaluation.convertdisp1 stores disp1 in a float16 array
        # (values beyond float16 range become inf there as well)
        with np.errstate(over="ignore"):
            d1 = d1.astype(np.float16)

        data = {"d1": d1, "d2": d2, "fl": fl}
        for name in self.GT_FILES:
            data[name] = ds[name][start:end]
        return data, nonfinite


# --------------------------------------------------------------------------
# Per-chunk error computation (same operations as evaluation.py, row-wise)
# --------------------------------------------------------------------------

def _stereo_epe(sub, gt):
    # == np.min(np.abs(gt.astype(f32) - sub.astype(f32)[:, None]), axis=-1).astype(f64)
    diff = gt.astype(np.float32)
    np.subtract(diff, sub.astype(np.float32)[:, None], out=diff)
    np.abs(diff, out=diff)
    return diff.min(axis=-1).astype(np.float64)


def _flow_epe(sub, gt):
    diff = (gt - sub[:, None, :]).astype(np.float64, copy=False)
    return np.min(np.linalg.norm(diff, axis=2), axis=1)


def _len_maps(lenmean):
    return [lenmean < 10, (lenmean >= 10) & (lenmean < 40), lenmean >= 40]


class _RegionStats:
    """Per-region (index 0 = all pixels) counts and sums from which the
    reference metrics are reconstructed exactly."""

    def __init__(self, n_regions, flags, with_mean=False, with_wauc=False):
        self.valid = np.zeros(n_regions, np.int64)
        self.flags = {name: np.zeros(n_regions, np.int64) for name in flags}
        self.epe_sum = np.zeros(n_regions, np.float64) if with_mean else None
        self.wauc_hist = np.zeros((n_regions, len(WAUC_THRESHOLDS) + 1), np.int64) if with_wauc else None

    def update(self, epe, flags, masks):
        valid = ~np.isnan(epe)
        bins = np.searchsorted(WAUC_THRESHOLDS, epe, side="left") if self.wauc_hist is not None else None
        for r, mask in enumerate([None] + masks):
            v = valid if mask is None else (valid & mask)
            self.valid[r] += np.count_nonzero(v)
            for name, flag in flags.items():
                self.flags[name][r] += np.count_nonzero(flag if mask is None else (flag & mask))
            if self.epe_sum is not None:
                self.epe_sum[r] += epe[v].sum()
            if bins is not None:
                self.wauc_hist[r] += np.bincount(bins[v], minlength=self.wauc_hist.shape[1])

    def ratio(self, name):
        # == 100 * (flag & map).sum() / (~isnan(epe) & map).sum()
        with np.errstate(divide="ignore", invalid="ignore"):
            return [float(100 * c / v) for c, v in zip(self.flags[name], self.valid)]

    def mean(self):
        # == np.nanmean(epe[map])
        with np.errstate(divide="ignore", invalid="ignore"):
            return [float(s / v) for s, v in zip(self.epe_sum, self.valid)]

    def wauc(self):
        # same arithmetic as evaluation.getWAUCmap; count(epe <= delta_i) = cumsum(hist)[i-1]
        result = []
        for hist, n in zip(self.wauc_hist, self.valid):
            cum = np.cumsum(hist)
            wauc = 0
            sum_wi = 0
            for i in range(1, 101):
                wi = 1 - ((i - 1) / 100.0)
                wauc += wi * cum[i - 1]
                sum_wi += wi
            with np.errstate(divide="ignore", invalid="ignore"):
                result.append(float(100 * wauc / (n * sum_wi)))
        return result


class _SceneFlowStats:
    def __init__(self):
        self.d1 = _RegionStats(10, ["onepx", "d1"], with_mean=True)
        self.d2 = _RegionStats(10, ["onepx", "d2"], with_mean=True)
        self.fl = _RegionStats(12, ["fl", "onepx"], with_mean=True, with_wauc=True)
        self.sf = _RegionStats(12, ["sf", "onepx"])

    def update(self, c):
        with warnings.catch_warnings():
            # nanmean warns for all-nan rows, which is expected (as in evaluation.py)
            warnings.simplefilter("ignore", category=RuntimeWarning)
            d1_lenmean = np.nanmean(c["gt_d1"], axis=-1)
            d2_lenmean = np.nanmean(c["gt_d2"], axis=-1)
            d1_abslenmean = np.nanmean(np.abs(c["gt_d1"]), axis=-1)
            d2_abslenmean = np.nanmean(np.abs(c["gt_d2"]), axis=-1)
            gt_veclen = np.linalg.norm(c["gt_fl"].astype(np.float64), axis=-1)
            fl_lenmean = np.nanmean(gt_veclen, axis=1)

        sky, rigid = c["sky"], c["rigid"]

        # D1 / D2 (evaluation.get_errors_stereo)
        d1_epe = _stereo_epe(c["d1"], c["gt_d1"])
        d1 = (d1_epe > 3) & (d1_epe > 0.05 * np.abs(c["gt_d1"]).max(axis=-1))
        d2_epe = _stereo_epe(c["d2"], c["gt_d2"])
        d2 = (d2_epe > 3) & (d2_epe > 0.05 * np.abs(c["gt_d2"]).max(axis=-1))

        for stats, name, epe, flag, det, mat, lenmean in [
            (self.d1, "d1", d1_epe, d1, c["det_d1"], c["mat_d1"], d1_lenmean),
            (self.d2, "d2", d2_epe, d2, c["det_d2"], c["mat_d2"], d2_lenmean),
        ]:
            masks = [~det, det, ~sky, sky, ~mat, mat] + _len_maps(lenmean)
            stats.update(epe, {"onepx": epe > 1, name: flag}, masks)

        # Flow (evaluation.get_errors_flow)
        fl_epe = _flow_epe(c["fl"], c["gt_fl"])
        fl = (fl_epe > 3) & (fl_epe > 0.05 * gt_veclen.max(axis=1))
        masks = [~c["det_fl"], c["det_fl"], ~rigid, rigid, ~c["mat_fl"], c["mat_fl"], ~sky, sky] + _len_maps(fl_lenmean)
        self.fl.update(fl_epe, {"fl": fl, "onepx": fl_epe > 1}, masks)

        # Scene flow (evaluation.get_errors_sceneflow)
        detmap_sf = c["det_d1"] | c["det_d2"] | c["det_fl"]
        matmap_sf = c["mat_d1"] | c["mat_d2"] | c["mat_fl"]
        lenmap3 = (d1_abslenmean > 40) | (d2_abslenmean > 40) | (fl_lenmean > 40)
        lenmap2 = ((d1_abslenmean > 10) | (d2_abslenmean > 10) | (fl_lenmean > 10)) & (~lenmap3)
        lenmap1 = (~lenmap2) & (~lenmap3)
        masks = [~detmap_sf, detmap_sf, ~rigid, rigid, ~matmap_sf, matmap_sf, ~sky, sky, lenmap1, lenmap2, lenmap3]
        sf_epe = d1_epe + d2_epe + fl_epe
        self.sf.update(sf_epe, {"sf": d1 | d2 | fl, "onepx": (d1_epe > 1) | (d2_epe > 1) | (fl_epe > 1)}, masks)

        return d1_epe, d2_epe, fl_epe

    def errors_dict(self):
        groups = [
            (["SF", "1px_SF"], SUBNAMES_FL, [self.sf.ratio("sf"), self.sf.ratio("onepx")]),
            (["1px_D1", "Abs_D1", "D1"], SUBNAMES_D, [self.d1.ratio("onepx"), self.d1.mean(), self.d1.ratio("d1")]),
            (["1px_D2", "Abs_D2", "D2"], SUBNAMES_D, [self.d2.ratio("onepx"), self.d2.mean(), self.d2.ratio("d2")]),
            (["EPE_Fl", "Fl", "1px_Fl", "WAUC_Fl"], SUBNAMES_FL,
             [self.fl.mean(), self.fl.ratio("fl"), self.fl.ratio("onepx"), self.fl.wauc()]),
        ]
        errors_dict = {}
        for errnames, subnames, values in groups:
            for ename, err in zip(errnames, values):
                errors_dict.update(dict(zip([f"err_{ename}_{i}" for i in subnames], err)))
        return errors_dict


# --------------------------------------------------------------------------
# Hero-frame images
# --------------------------------------------------------------------------

def _save_hero_images(outdir, i, c, d1_epe, d2_epe, fl_epe):
    shape = (HERO_H, HERO_W)
    plasma = plt.get_cmap("plasma")
    gray = dict(cmap="gray", vmin=0, vmax=1)

    for name, sub, epe in [("d1", c["d1"], d1_epe), ("d2", c["d2"], d2_epe)]:
        disp = sub.reshape(shape).astype(np.float32)
        disp = np.clip(disp / HERO_FRAMES_SCALING_DISP[i], 0, 1)
        plt.imsave(os.path.join(outdir, f"{name}img_{i:02d}.png"), plasma(disp))
        plt.imsave(os.path.join(outdir, f"{name}errimg_{i:02d}.png"), geterrorimage(epe.reshape(shape)), **gray)

    flow = c["fl"].reshape(shape + (2,)).astype(np.float32)
    plt.imsave(os.path.join(outdir, f"flimg_{i:02d}.png"),
               flow_plot.colorplot_light(flow, auto_scale=False, max_scale=HERO_FRAMES_SCALING_FLOW[i]))
    plt.imsave(os.path.join(outdir, f"flerrimg_{i:02d}.png"), geterrorimage(fl_epe.reshape(shape)), **gray)

    sf_epe = np.maximum(np.maximum(d1_epe, d2_epe), fl_epe)
    plt.imsave(os.path.join(outdir, f"sferrimg_{i:02d}.png"), geterrorimage(sf_epe.reshape(shape)), **gray)


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def _process_chunk(inputs, stats, start, end, hero, img_outputdir):
    # all chunk arrays are released when this function returns
    c, nonfinite = inputs.read(start, end, hero)
    d1_epe, d2_epe, fl_epe = stats.update(c)
    if hero is not None:
        _save_hero_images(img_outputdir, hero, c, d1_epe, d2_epe, fl_epe)
    return nonfinite


def evaluate_submission_sceneflow_optimized(d1_file, d2_file, fl_file, img_outputdir, chunk_frames=None):
    """Streaming equivalent of evaluation.evaluate_submission_sceneflow.

    chunk_frames: subsampled frames per chunk (default SPRING_EVAL_CHUNK_FRAMES or 40).
    Peak memory grows roughly linearly with it; the hero frames are always one
    chunk each (2,073,600 rows).
    """
    chunk_frames = chunk_frames or DEFAULT_CHUNK_FRAMES
    print("=== Starting Memory-Optimized Scene Flow Evaluation ===")
    check_memory()

    os.makedirs(img_outputdir, exist_ok=True)
    stats = _SceneFlowStats()
    plan = _chunk_plan(chunk_frames)
    nonfinite = 0
    t0 = time.time()

    with _Inputs(d1_file, d2_file, fl_file) as inputs:
        print(f"Inputs validated. Processing {_eval_len()} rows in {len(plan)} chunks "
              f"({chunk_frames} frames x {REDUCED_SIZE} rows, plus {NUM_HERO} hero frames).", flush=True)
        for k, (start, end, hero) in enumerate(plan):
            nonfinite += _process_chunk(inputs, stats, start, end, hero, img_outputdir)
            if hero is not None or k % 10 == 0 or k == len(plan) - 1:
                label = f"hero frame {hero}" if hero is not None else f"rows {start}-{end}"
                print(f"  chunk {k + 1}/{len(plan)} ({label}), {time.time() - t0:.0f}s elapsed | ", end="")
                check_memory()

    if nonfinite:
        print(f"Submission contains {nonfinite} nan or inf values! They were replaced (np.nan_to_num).")

    errors_dict = stats.errors_dict()
    pprint(errors_dict)

    print(f"\n=== Memory-Optimized Evaluation Complete ({time.time() - t0:.0f}s) ===")
    check_memory()
    return errors_dict
