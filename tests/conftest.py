"""Shared pytest fixtures for RS Studio DAW tests."""

from __future__ import annotations

from pathlib import Path
import pytest

from rs_daw.fixtures import build_blues_shuffle_midi, build_drop_d_riff_midi
from rs_daw.midi import MidiFile


@pytest.fixture
def project_root() -> Path:
    return Path(__file__).resolve().parent.parent


@pytest.fixture
def blues_midi() -> MidiFile:
    return build_blues_shuffle_midi()


@pytest.fixture
def drop_d_midi() -> MidiFile:
    return build_drop_d_riff_midi()
