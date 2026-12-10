/* RS Studio DAW — Resizable panes: drag handles bound to CSS variables, persisted per layout
 *
 * A Splitter owns one CSS length variable (e.g. --st-browser-w) on a layout element. Dragging the
 * handle, or focusing it and pressing arrow keys (Shift = larger steps, Home/End = min/max),
 * changes the variable; double-click restores the default. Sizes persist in localStorage and are
 * re-clamped when the window shrinks, so a stored size can never push a pane off-screen.
 */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});
  const STORAGE_PREFIX = "rsdaw.layout.";

  /** Clamp a size to [min, max], where max may depend on the available space. */
  function clampSize(value, min, max) {
    const hi = Math.max(min, max);
    return Math.round(Math.max(min, Math.min(hi, value)));
  }

  function storage() {
    try {
      return global.localStorage || null;
    } catch (err) {
      return null;
    }
  }

  class Splitter {
    /**
     * options: {host: element holding the CSS var, variable: "--st-browser-w", axis: "x" | "y",
     *           initial, min, max (number or () => number), sign: +1 (drag right/down grows) or -1,
     *           key: storage key, label: accessible name, onChange(size)}
     */
    constructor(handle, options) {
      this.handle = handle;
      this.opts = Object.assign({ axis: "x", sign: 1, min: 120 }, options);
      this.size = this._restore();
      this._drag = null;
      handle.setAttribute("role", "separator");
      handle.setAttribute("tabindex", "0");
      handle.setAttribute("aria-orientation", this.opts.axis === "x" ? "vertical" : "horizontal");
      handle.setAttribute("aria-label", this.opts.label || "Resize");
      handle.title = (this.opts.label || "Resize") + " — drag, or use arrow keys; double-click to reset";
      handle.addEventListener("pointerdown", (ev) => this._down(ev));
      handle.addEventListener("pointermove", (ev) => this._move(ev));
      handle.addEventListener("pointerup", (ev) => this._up(ev));
      handle.addEventListener("pointercancel", (ev) => this._up(ev));
      handle.addEventListener("dblclick", () => this.set(this.opts.initial, true));
      handle.addEventListener("keydown", (ev) => this._key(ev));
      this.apply();
    }

    get max() {
      const m = this.opts.max;
      return typeof m === "function" ? m() : m === undefined ? Infinity : m;
    }

    _restore() {
      const store = storage();
      const saved = store ? Number(store.getItem(STORAGE_PREFIX + this.opts.key)) : NaN;
      return Number.isFinite(saved) && saved > 0 ? saved : this.opts.initial;
    }

    /** Re-apply (and re-clamp) the current size, e.g. after a window resize. */
    apply() {
      const size = clampSize(this.size, this.opts.min, this.max);
      this.opts.host.style.setProperty(this.opts.variable, size + "px");
      this.handle.setAttribute("aria-valuenow", String(size));
      this.handle.setAttribute("aria-valuemin", String(this.opts.min));
      if (Number.isFinite(this.max)) {
        this.handle.setAttribute("aria-valuemax", String(Math.round(this.max)));
      }
      this.current = size;
      return size;
    }

    set(value, persist) {
      this.size = clampSize(value, this.opts.min, this.max);
      const size = this.apply();
      if (persist) {
        const store = storage();
        if (store) {
          store.setItem(STORAGE_PREFIX + this.opts.key, String(size));
        }
      }
      if (this.opts.onChange) {
        this.opts.onChange(size);
      }
      return size;
    }

    _pos(ev) {
      return this.opts.axis === "x" ? ev.clientX : ev.clientY;
    }

    _down(ev) {
      if (ev.button !== 0) {
        return;
      }
      ev.preventDefault();
      this.handle.setPointerCapture && this.handle.setPointerCapture(ev.pointerId);
      this._drag = { start: this._pos(ev), size: this.current };
      this.handle.classList.add("dragging");
      global.document.body.classList.add("is-resizing", this.opts.axis === "x" ? "resize-x" : "resize-y");
    }

    _move(ev) {
      if (!this._drag) {
        return;
      }
      const delta = (this._pos(ev) - this._drag.start) * this.opts.sign;
      this.set(this._drag.size + delta, false);
    }

    _up() {
      if (!this._drag) {
        return;
      }
      this._drag = null;
      this.handle.classList.remove("dragging");
      global.document.body.classList.remove("is-resizing", "resize-x", "resize-y");
      this.set(this.current, true);
    }

    _key(ev) {
      const step = ev.shiftKey ? 64 : 16;
      const grow = this.opts.axis === "x" ? ["ArrowRight", "ArrowLeft"] : ["ArrowDown", "ArrowUp"];
      let next = null;
      if (ev.key === grow[0]) {
        next = this.current + step * this.opts.sign;
      } else if (ev.key === grow[1]) {
        next = this.current - step * this.opts.sign;
      } else if (ev.key === "Home") {
        next = this.opts.min;
      } else if (ev.key === "End") {
        next = this.max;
      }
      if (next !== null) {
        ev.preventDefault();
        this.set(next, true);
      }
    }
  }

  RSDaw.Splitter = Splitter;
  RSDaw.clampSize = clampSize;
  RSDaw.LAYOUT_STORAGE_PREFIX = STORAGE_PREFIX;
})(typeof window !== "undefined" ? window : globalThis);
