/* RS Studio DAW — Main Application Bootstrapper, Router & Keyboard Shortcuts */
(function (global) {
  "use strict";

  const RSDaw = (global.RSDaw = global.RSDaw || {});

  function initStudioApp() {
    const doc = global.document;
    if (!doc) {
      return null;
    }

    const homeRoot = doc.getElementById("view-home");
    const highwayRoot = doc.getElementById("view-highway");
    const studioRoot = doc.getElementById("view-studio");
    const jamRoot = doc.getElementById("view-jam");
    const hintEl = doc.getElementById("shortcuts-hint");
    const statusEl = doc.getElementById("status-message");
    const badgeEl = doc.getElementById("offline-badge");
    const fileInput = doc.getElementById("chart-file-input");
    const navButtons = doc.querySelectorAll(".nav-btn");

    const store = new RSDaw.StudioStore();
    const loader = new RSDaw.StudioLoader();
    const synth = new RSDaw.WebSynth();
    // One MIDI connection for the whole app: the Studio and the Jam room each listen while active.
    const midi = RSDaw.WebMidiInput ? new RSDaw.WebMidiInput() : null;
    // One frame governor for the whole app: 30 or 60 fps from device specs + measured cost.
    const governor = new RSDaw.FrameGovernor({ mode: store.getState().frameRateMode });

    let highwayView = null;
    let homeView = null;
    let studioView = null;
    let jamView = null;

    const transport = new RSDaw.TransportController(store, {
      governor: governor,
      onTick: function (timeSec) {
        if (highwayView && store.getState().route === "highway") {
          highwayView.drawFrame(timeSec);
        }
      },
      onWindowAdvance: function (prevTime, nextTime, state) {
        synth.dispatchWindow(prevTime, nextTime, state);
      },
    });

    async function openSong(songId, arrIndex) {
      transport.pause();
      const chart = await loader.loadSongChart(songId);
      store.setState(
        {
          activeChart: chart,
          activeArrangementIndex: Math.max(0, arrIndex || 0),
          currentTime: 0,
          loopSectionId: null,
          route: "highway",
          statusText: "Loaded '" + chart.title + "' (" + chart.bpm + " BPM) on the 3D highway.",
        },
        "app:openSong"
      );
    }

    function previewPitch(pitch, preset) {
      synth.ensureContext();
      synth.triggerNote(pitch, 0.7, 102, preset || "plucked_clean");
    }

    homeView = new RSDaw.HomeView(homeRoot, store, {
      openSong: openSong,
      previewPitch: previewPitch,
      openDemo: function (demoId) {
        store.setState({ route: "studio" }, "nav:demo");
        if (studioView) {
          studioView.openDemo(demoId);
        }
      },
    });
    highwayView = new RSDaw.HighwayView(highwayRoot, store, transport, synth);

    function openChartInHighway(chart, arrIndex) {
      transport.pause();
      const firstSection = (chart.sections || [])[0];
      store.setState(
        {
          activeChart: chart,
          activeArrangementIndex: Math.max(0, arrIndex || 0),
          currentTime: 0,
          loopSectionId: firstSection ? firstSection.id : null,
          route: "highway",
          statusText: "Studio loop '" + chart.title + "' on the 3D highway (looping) — groove edits in the Studio stay in sync.",
        },
        "app:openStudioChart"
      );
    }

    if (studioRoot && RSDaw.StudioView) {
      studioView = new RSDaw.StudioView(studioRoot, store, {
        synth: synth,
        governor: governor,
        library: global.RSDawLibrary,
        midi: midi,
        openChartInHighway: openChartInHighway,
      });
    }

    if (jamRoot && RSDaw.JamView) {
      jamView = new RSDaw.JamView(jamRoot, store, {
        synth: synth,
        sampler: studioView ? studioView.sampler : null,
        library: global.RSDawLibrary,
        midi: midi,
        api: studioView ? studioView.api : null,
        openSessionInStudio: function (sessionId) {
          store.setState({ route: "studio" }, "nav:jam-save");
          return studioView ? studioView.openSession(sessionId) : null;
        },
      });
    }

    const HINTS = {
      home: "Open a song or go to Studio DAW to make one",
      highway: "Shortcuts: Space Play/Pause · Left/Right Seek · R Rewind · M Metronome",
      studio: "Space Play/Stop · R Record · A–' Play notes · Z/X Octave · M Click · Ctrl+Z Undo · Del Delete note",
      jam: "Space Start/Stop the band · A–' Play notes · Z/X Octave · MIDI keyboards work too",
    };
    let lastRoute = null;

    function syncShell(state, _prev, reason) {
      if (statusEl) {
        statusEl.textContent = state.statusText;
      }
      if (badgeEl) {
        badgeEl.textContent =
          state.dataSource === "local-server" ? "Local Server · Offline" : "Standalone Offline";
      }

      if (state.frameRateMode !== prevMode) {
        prevMode = state.frameRateMode;
        governor.setMode(state.frameRateMode);
        try {
          global.localStorage.setItem(RSDaw.FRAME_MODE_KEY, state.frameRateMode);
        } catch (err) {
          /* private mode / storage disabled */
        }
      }

      if (state.route !== lastRoute) {
        doc.body.classList.toggle("route-studio", state.route === "studio");
        syncChromeHeight();
        navButtons.forEach((btn) => {
          const active = btn.getAttribute("data-route") === state.route;
          btn.classList.toggle("active", active);
          btn.setAttribute("aria-current", active ? "page" : "false");
        });
        if (homeRoot) {
          homeRoot.classList.toggle("active", state.route === "home");
        }
        if (highwayRoot) {
          highwayRoot.classList.toggle("active", state.route === "highway");
        }
        if (studioRoot) {
          studioRoot.classList.toggle("active", state.route === "studio");
        }
        if (jamRoot) {
          jamRoot.classList.toggle("active", state.route === "jam");
        }
        if (hintEl) {
          hintEl.textContent = HINTS[state.route] || "";
        }
        if (studioView) {
          if (state.route === "studio") {
            studioView.show();
          } else if (lastRoute === "studio") {
            studioView.hide();
          }
        }
        if (jamView) {
          if (state.route === "jam") {
            jamView.show();
          } else if (lastRoute === "jam") {
            jamView.hide();
          }
        }
        lastRoute = state.route;
      }

      if (state.route === "studio") {
        if (studioView && String(reason).indexOf("transport:") !== 0) {
          studioView.render();
        }
        return;
      }
      if (state.route === "jam") {
        return; // the Jam room renders itself
      }

      // Studio bookkeeping (busy flags, session saves) never needs to rebuild the other views;
      // only a synced chart matters, and only to the highway.
      const why = String(reason || "");
      if (why.indexOf("studio:") === 0 && !(why === "studio:chart-sync" && state.route === "highway")) {
        return;
      }

      if (reason === "transport:tick") {
        if (state.route === "highway") {
          highwayView._syncControls(
            state.activeChart,
            store.getActiveArrangement(),
            state
          );
        }
        return;
      }

      if (state.route === "home") {
        homeView.render();
      } else {
        highwayView.render();
      }
    }

    // The Studio is a full-viewport workspace: its height is the window minus the app chrome.
    function syncChromeHeight() {
      const top = doc.querySelector(".topbar");
      const bottom = doc.querySelector(".statusbar");
      const chrome = (top ? top.offsetHeight : 0) + (bottom ? bottom.offsetHeight : 0);
      doc.documentElement.style.setProperty("--chrome-h", chrome + "px");
    }
    global.addEventListener("resize", syncChromeHeight);

    let prevMode = store.getState().frameRateMode;
    store.subscribe(syncShell);

    navButtons.forEach((btn) => {
      btn.addEventListener("click", () => {
        const route = btn.getAttribute("data-route");
        if (route !== "highway") {
          transport.pause();
        }
        store.setState({ route: route }, "nav:switch");
      });
    });

    if (fileInput) {
      fileInput.addEventListener("change", (ev) => {
        const file = ev.target.files && ev.target.files[0];
        if (!file) {
          return;
        }
        const reader = new global.FileReader();
        reader.onload = function () {
          try {
            const chart = loader.parseLocalChartJson(String(reader.result || ""));
            transport.pause();
            store.setState(
              {
                activeChart: chart,
                activeArrangementIndex: 0,
                currentTime: 0,
                loopSectionId: null,
                route: "highway",
                statusText: "Loaded local chart file: " + file.name,
              },
              "app:localFile"
            );
          } catch (err) {
            store.setState(
              { statusText: "Failed to parse chart JSON: " + err.message },
              "app:error"
            );
          }
        };
        reader.readAsText(file);
        fileInput.value = "";
      });
    }

    doc.addEventListener("keydown", (ev) => {
      const tag = ev.target && ev.target.tagName ? ev.target.tagName.toLowerCase() : "";
      if (tag === "input" || tag === "select" || tag === "textarea") {
        return;
      }
      if (store.getState().route !== "highway") {
        return;
      }
      if (ev.code === "Space") {
        ev.preventDefault();
        synth.ensureContext();
        transport.togglePlay();
      } else if (ev.code === "KeyR") {
        transport.stop();
      } else if (ev.code === "ArrowLeft") {
        transport.nudge(-2.0);
      } else if (ev.code === "ArrowRight") {
        transport.nudge(2.0);
      } else if (ev.code === "KeyM") {
        const cur = store.getState().metronomeEnabled;
        store.setState({ metronomeEnabled: !cur }, "keys:metro");
      }
    });

    let userNavigated = false;
    navButtons.forEach((btn) => btn.addEventListener("click", () => (userNavigated = true)));

    loader.loadInitialBundle().then((bundle) => {
      if (bundle.source === "local-server") {
        // With the local server available, the app opens on the Studio (the DAW is the product).
        if (!userNavigated && store.getState().route === "home") {
          store.setState({ route: "studio" }, "app:landing");
        }
        if (global.fetch) {
          global
            .fetch("/api/demos", { cache: "no-store" })
            .then((resp) => (resp.ok ? resp.json() : { demos: [] }))
            .then((data) => store.setState({ demos: data.demos || [] }, "app:demos"))
            .catch(() => null);
        }
      }
      store.setState(
        {
          catalog: bundle.catalog,
          tunings: bundle.tunings,
          instruments: bundle.instruments,
          dataSource: bundle.source,
          statusText:
            "Loaded " +
            bundle.catalog.length +
            " synthetic fixture(s) and " +
            bundle.tunings.length +
            " tuning(s) offline.",
        },
        "app:boot"
      );
      if (bundle.catalog.length > 0 && !store.getState().activeChart) {
        loader.loadSongChart(bundle.catalog[0].id).then((chart) => {
          store.setState({ activeChart: chart }, "app:preload");
        });
      }
    });

    syncShell(store.getState(), store.getState(), "app:init");

    const app = {
      store: store,
      loader: loader,
      transport: transport,
      synth: synth,
      governor: governor,
      studio: studioView,
      jam: jamView,
      midi: midi,
      openSong: openSong,
    };
    RSDaw.app = app;
    return app;
  }

  RSDaw.initStudioApp = initStudioApp;

  if (typeof global.document !== "undefined") {
    if (global.document.readyState === "loading") {
      global.document.addEventListener("DOMContentLoaded", initStudioApp);
    } else {
      initStudioApp();
    }
  }
})(typeof window !== "undefined" ? window : globalThis);
