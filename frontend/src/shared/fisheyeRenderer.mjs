// WebGL drawing of a flattened fisheye picture. The mapping in the fragment
// shader mirrors fisheyeSourcePoint() and fisheyeFitSourcePoint() in
// ../fisheyeView.mjs.
import { fisheyeFitExtent, fisheyeFitScale, fisheyeViewRotation, fisheyeViewScale, panoramaVerticalFov } from "../fisheyeView.mjs";

const VERTEX_SHADER = `
attribute vec2 aPosition;
varying vec2 vView;
void main() {
  vView = aPosition;
  gl_Position = vec4(aPosition, 0.0, 1.0);
}`;

const FRAGMENT_SHADER = `
precision highp float;
uniform sampler2D uFrame;
uniform vec2 uScale;
uniform mat3 uRotation;
uniform vec2 uCenter;
uniform vec2 uRadius;
uniform float uHalfFov;
uniform float uPanorama;
uniform vec2 uSpan;
uniform float uFit;
uniform vec2 uFitExtent;
varying vec2 vView;
void main() {
  vec2 p = vView * uScale;
  vec3 lens;
  bool outside = false;
  if (uFit > 0.5) {
    float longitude = p.x;
    float latitude = 2.0 * atan(p.y * 0.5);
    outside = abs(longitude) > uFitExtent.x || abs(latitude) > uFitExtent.y;
    lens = vec3(cos(latitude) * sin(longitude), sin(latitude), cos(latitude) * cos(longitude));
  } else {
    float r = length(p);
    float theta = 2.0 * atan(r * 0.5);
    vec3 direction = r > 1e-6 ? vec3(p * (sin(theta) / r), cos(theta)) : vec3(0.0, 0.0, 1.0);
    lens = uRotation * direction;
  }
  float fromCentre = acos(clamp(lens.z, -1.0, 1.0)) / uHalfFov;
  float planar = length(lens.xy);
  vec2 unit = planar > 1e-6 ? lens.xy / planar : vec2(0.0);
  vec2 uv = uCenter + vec2(unit.x, -unit.y) * fromCentre * uRadius;
  if (uPanorama > 0.5) {
    fromCentre = 0.0;
    uv = uCenter + vec2(atan(lens.x, lens.z) / uSpan.x, -asin(clamp(lens.y, -1.0, 1.0)) / uSpan.y);
  }
  if (outside || fromCentre > 1.0 || uv.x < 0.0 || uv.x > 1.0 || uv.y < 0.0 || uv.y > 1.0) {
    gl_FragColor = vec4(0.0, 0.0, 0.0, 1.0);
  } else {
    gl_FragColor = vec4(texture2D(uFrame, uv).rgb, 1.0);
  }
}`;

function compile(gl, type, source) {
  const shader = gl.createShader(type);
  gl.shaderSource(shader, source);
  gl.compileShader(shader);
  if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
    const message = gl.getShaderInfoLog(shader);
    gl.deleteShader(shader);
    throw new Error(`Fisheye shader failed to compile: ${message}`);
  }
  return shader;
}

/**
 * Renderer bound to one canvas. Returns null when WebGL is unavailable.
 *
 * upload(media) copies the current frame of a <video> or <img>; draw(view,
 * lens) paints the flattened view. Both throw on failure (for example a
 * cross-origin frame), so the caller can fall back to the round picture.
 */
export function createFisheyeRenderer(canvas) {
  const gl = canvas.getContext("webgl", { alpha: false, antialias: false, preserveDrawingBuffer: false });
  if (!gl) return null;
  let program = null;
  let uniforms = null;
  let frameWidth = 0;
  let frameHeight = 0;

  function setup() {
    program = gl.createProgram();
    gl.attachShader(program, compile(gl, gl.VERTEX_SHADER, VERTEX_SHADER));
    gl.attachShader(program, compile(gl, gl.FRAGMENT_SHADER, FRAGMENT_SHADER));
    gl.linkProgram(program);
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
      throw new Error(`Fisheye shader failed to link: ${gl.getProgramInfoLog(program)}`);
    }
    gl.useProgram(program);
    gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
    const position = gl.getAttribLocation(program, "aPosition");
    gl.enableVertexAttribArray(position);
    gl.vertexAttribPointer(position, 2, gl.FLOAT, false, 0, 0);
    gl.bindTexture(gl.TEXTURE_2D, gl.createTexture());
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    uniforms = Object.fromEntries(["uFrame", "uScale", "uRotation", "uCenter", "uRadius", "uHalfFov", "uPanorama", "uSpan", "uFit", "uFitExtent"]
      .map((name) => [name, gl.getUniformLocation(program, name)]));
    gl.uniform1i(uniforms.uFrame, 0);
    frameWidth = 0;
    frameHeight = 0;
  }
  setup();

  return {
    /** Rebuild GPU state after the browser restored a lost context. */
    restore: setup,
    hasFrame: () => frameWidth > 0 && frameHeight > 0,
    frameAspect: () => (frameHeight > 0 ? frameWidth / frameHeight : 0),
    upload(media) {
      const width = media.videoWidth || media.naturalWidth || 0;
      const height = media.videoHeight || media.naturalHeight || 0;
      if (!width || !height) return false;
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, media);
      frameWidth = width;
      frameHeight = height;
      return true;
    },
    /** Paint a view, or with view null the whole picture fitted to the canvas. */
    draw(view, lens) {
      if (!frameWidth || !frameHeight || !canvas.width || !canvas.height) return;
      const fitted = view ? null : fisheyeFitExtent(lens, frameWidth / frameHeight);
      const scale = fitted ? fisheyeFitScale(fitted, canvas.width / canvas.height) : fisheyeViewScale(view.fov, canvas.width / canvas.height);
      const m = fisheyeViewRotation(view || { yaw: 0, pitch: 0 });
      gl.uniform1f(uniforms.uFit, fitted ? 1 : 0);
      gl.uniform2f(uniforms.uFitExtent, fitted?.side || 0, fitted?.up || 0);
      gl.viewport(0, 0, canvas.width, canvas.height);
      gl.uniform2f(uniforms.uScale, scale.x, scale.y);
      // WebGL takes matrices column by column.
      gl.uniformMatrix3fv(uniforms.uRotation, false, [m[0], m[3], m[6], m[1], m[4], m[7], m[2], m[5], m[8]]);
      gl.uniform2f(uniforms.uCenter, lens.centerX, lens.centerY);
      gl.uniform2f(uniforms.uRadius, lens.radius, lens.radius * (frameWidth / frameHeight));
      gl.uniform1f(uniforms.uHalfFov, (lens.fov / 2) * (Math.PI / 180));
      gl.uniform1f(uniforms.uPanorama, lens.panorama ? 1 : 0);
      gl.uniform2f(uniforms.uSpan, lens.fov * (Math.PI / 180), panoramaVerticalFov(lens, frameWidth / frameHeight) * (Math.PI / 180));
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
    },
    dispose() {
      gl.getExtension("WEBGL_lose_context")?.loseContext();
    },
  };
}
