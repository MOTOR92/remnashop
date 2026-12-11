import { useEffect, useRef } from "react";

import { DEFAULT_TIME_SCALE, type ShaderUniforms } from "@app/shader-state";
import { compileShaderGradient } from "@shared/lib/shader-gradient";
import { hexToRgbNormalized } from "@shared/lib/color";
import { resolveShaderStops } from "@shared/lib/shader-palette";
import {
  useEffectiveAccentColor,
  useEffectiveShaderColors,
  useEffectiveShaderEnabled,
} from "@entities/appearance/use-appearance";

const MIN_FRAME_INTERVAL_MS = 1000 / 30;
const BUFFER_SCALE = 0.5;
// No input for this long and the animation eases to a stop, freeing the GPU
const IDLE_TIMEOUT_MS = 30_000;
const EASE_DURATION_MS = 2_000;
const ACTIVITY_EVENTS = ["pointermove", "pointerdown", "keydown", "wheel", "touchstart", "scroll"] as const;
// Safari drops the context on sleep/wake, GPU switches and memory pressure; past this many losses the canvas is hidden for good
const MAX_CONTEXT_LOSSES = 5;
// A GPU that can't keep up shows as rAF falling behind; past this median frame interval the background freezes
const SLOW_FRAME_INTERVAL_MS = 100;
const FRAME_SAMPLE_SIZE = 30;
// shader compile and the first page render stall the opening frames on any GPU
const WARMUP_FRAMES = 10;

/** App-wide noise-gradient background on one full-viewport canvas, mounted once at the app root. */
export function ShaderBackground() {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const uniformsRef = useRef<ShaderUniforms | null>(null);
  const loopRef = useRef<{ resume: () => void; stop: () => void } | null>(null);
  // off keeps the last frame on screen: the brand gradient stays, the GPU rests
  const enabledRef = useRef(true);
  const accentColor = useEffectiveAccentColor();
  const shaderColors = useEffectiveShaderColors();
  const shaderEnabled = useEffectiveShaderEnabled();

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;

    let gl: WebGL2RenderingContext | null;
    try {
      // null on software rendering (SwiftShader, llvmpipe, blocklisted driver): the noise would crawl on the CPU
      gl = canvas.getContext("webgl2", { failIfMajorPerformanceCaveat: true });
    } catch {
      gl = null;
    }
    // Safari hands out an already-lost context once it has blocked WebGL for the site
    if (!gl || gl.isContextLost()) return;
    // `gl` narrowing doesn't survive into the closures below
    const context = gl;

    const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    // Half a CSS pixel per buffer pixel, upscaled by the browser: every fragment
    // costs 4 snoise() calls (~400 ALU ops), and a low-frequency gradient that
    // sits under a backdrop-blur has no detail to lose at quarter density.
    const resize = () => {
      canvas.width = Math.ceil(window.innerWidth * BUFFER_SCALE);
      canvas.height = Math.ceil(window.innerHeight * BUFFER_SCALE);
      context.viewport(0, 0, canvas.width, canvas.height);
    };

    const uniforms: ShaderUniforms = {
      uTime: { value: 0 },
      uTimeSin: { value: 0 },
      uScrollProgress: { value: 0 },
      uStops: { value: new Float32Array(12) },
      uUvScale: { value: 1 },
      uUvDistortionIterations: { value: 3 },
      uUvDistortionIntensity: { value: 0.15 },
    };

    let program: WebGLProgram | null = null;
    let locations = {} as Record<keyof ShaderUniforms, WebGLUniformLocation | null>;
    // Every GL object dies with the context, so a restored one needs all of this again.
    function setup(): boolean {
      program = compileShaderGradient(context);
      if (!program) return false;
      for (const name of Object.keys(uniforms) as (keyof ShaderUniforms)[]) {
        locations[name] = context.getUniformLocation(program, name);
      }
      context.useProgram(program);
      resize();
      return true;
    }
    if (!setup()) return;

    uniformsRef.current = uniforms;

    // Re-uploaded every frame so outside writes to `uniforms` (the effects below) apply on the next draw.
    function renderFrame() {
      context.uniform1f(locations.uTime, uniforms.uTime.value);
      context.uniform1f(locations.uTimeSin, uniforms.uTimeSin.value);
      context.uniform1f(locations.uScrollProgress, uniforms.uScrollProgress.value);
      context.uniform3fv(locations.uStops, uniforms.uStops.value);
      context.uniform1f(locations.uUvScale, uniforms.uUvScale.value);
      context.uniform1f(locations.uUvDistortionIterations, uniforms.uUvDistortionIterations.value);
      context.uniform1f(locations.uUvDistortionIntensity, uniforms.uUvDistortionIntensity.value);
      context.drawArrays(context.TRIANGLES, 0, 3);
    }
    renderFrame();

    function onResize() {
      resize();
      renderFrame();
    }
    window.addEventListener("resize", onResize);

    function onScroll() {
      uniforms.uScrollProgress.value = window.scrollY * 0.0005;
    }
    window.addEventListener("scroll", onScroll, { passive: true });

    let frame = 0;
    let timer = 0;

    let contextLosses = 0;

    function hideForGood() {
      stop();
      canvas!.style.display = "none";
    }

    function onContextLost(event: Event) {
      stop();
      // preventDefault() is what asks the browser for a webglcontextrestored
      if (++contextLosses > MAX_CONTEXT_LOSSES) return hideForGood();
      event.preventDefault();
    }

    function onContextRestored() {
      if (!setup()) return hideForGood();
      renderFrame();
      if (!reduceMotion && document.hasFocus()) start();
    }
    canvas.addEventListener("webglcontextlost", onContextLost, false);
    canvas.addEventListener("webglcontextrestored", onContextRestored, false);

    // Time is accumulated per frame rather than derived from a start timestamp,
    // so pauses (blur, idle) and the idle ease both keep uTime continuous.
    let elapsed = 0;
    let lastTick = performance.now();
    let lastActivity = lastTick;
    // 0..1 multiplier on animation speed, eased toward 0 while idle
    let motion = 1;
    let running = false;
    // set once the GPU proves too slow: the last frame stays, only resize and color changes redraw it
    let frozen = false;
    let warmup = WARMUP_FRAMES;
    const intervals: number[] = [];

    function checkFrameRate(interval: number) {
      if (warmup > 0) {
        warmup--;
        return;
      }
      intervals.push(interval);
      if (intervals.length < FRAME_SAMPLE_SIZE) return;
      // median: a single hitch (hidden tab, heavy React render) doesn't count
      const median = intervals.sort((a, b) => a - b)[FRAME_SAMPLE_SIZE >> 1];
      intervals.length = 0;
      if (median > SLOW_FRAME_INTERVAL_MS) {
        frozen = true;
        stop();
      }
    }

    // rafTime is set only on frames from the loop, not on the direct call from start()
    function render(rafTime?: number) {
      const now = performance.now();
      // A plain rAF chain would wake the renderer at display refresh (120Hz on
      // ProMotion) only to skip most frames; the motion is slow enough that 30fps
      // looks the same. rAF still aligns the draw to vsync and pauses in hidden tabs.
      if (running) {
        timer = window.setTimeout(() => {
          frame = requestAnimationFrame(render);
        }, MIN_FRAME_INTERVAL_MS);
      }
      const dt = now - lastTick;
      lastTick = now;

      const idle = now - lastActivity > IDLE_TIMEOUT_MS;
      motion = Math.min(1, Math.max(0, motion + (idle ? -dt : dt) / EASE_DURATION_MS));
      const eased = motion * motion * (3 - 2 * motion);
      elapsed += (dt / 1000) * DEFAULT_TIME_SCALE * eased;

      uniforms.uTime.value = elapsed;
      // one value per frame, not per fragment
      uniforms.uTimeSin.value = Math.sin(uniforms.uTime.value);
      if (enabledRef.current) renderFrame();
      if (idle && motion === 0) stop();
      else if (rafTime !== undefined && enabledRef.current) checkFrameRate(dt);
    }

    function start() {
      if (running || frozen || !enabledRef.current || context.isContextLost()) return;
      running = true;
      lastTick = performance.now();
      render();
    }

    function stop() {
      running = false;
      clearTimeout(timer);
      cancelAnimationFrame(frame);
    }

    function onActivity() {
      lastActivity = performance.now();
      start();
    }

    if (reduceMotion) {
      render();
    } else {
      start();
      // rAF stops only when the tab is hidden, not on blur, so a dashboard on
      // a second monitor would keep the GPU busy
      window.addEventListener("blur", stop);
      window.addEventListener("focus", onActivity);
      for (const event of ACTIVITY_EVENTS) window.addEventListener(event, onActivity, { passive: true });
    }

    loopRef.current = {
      resume() {
        renderFrame();
        if (!reduceMotion) onActivity();
      },
      stop,
    };

    return () => {
      uniformsRef.current = null;
      loopRef.current = null;
      stop();
      window.removeEventListener("blur", stop);
      window.removeEventListener("focus", onActivity);
      for (const event of ACTIVITY_EVENTS) window.removeEventListener(event, onActivity);
      window.removeEventListener("resize", onResize);
      window.removeEventListener("scroll", onScroll);
      canvas.removeEventListener("webglcontextlost", onContextLost);
      canvas.removeEventListener("webglcontextrestored", onContextRestored);
      context.deleteProgram(program);
      // No WEBGL_lose_context here: the canvas is reused across StrictMode/HMR
      // remounts, and a force-lost context breaks the next getContext() in Safari.
    };
  }, []);

  // saved values or a live preview; updates the running shader's uniforms in place.
  // Declared after the setup effect, so the first run finds the uniforms already there.
  useEffect(() => {
    const uniforms = uniformsRef.current;
    if (!uniforms) return;
    resolveShaderStops(accentColor, shaderColors).forEach((hex, i) =>
      uniforms.uStops.value.set(hexToRgbNormalized(hex), i * 3),
    );
    loopRef.current?.resume();
  }, [accentColor, shaderColors]);

  useEffect(() => {
    enabledRef.current = shaderEnabled;
    if (shaderEnabled) loopRef.current?.resume();
    else loopRef.current?.stop();
  }, [shaderEnabled]);

  return (
    <canvas
      ref={canvasRef}
      className="pointer-events-none fixed inset-0 -z-20 h-full w-full"
    />
  );
}
