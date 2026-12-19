/**
 * Geometric hover controller, ported from the lab's simulator.
 *
 * Source: wheeled_uav/controllers/hover.py — compute_hover_control() in
 * https://github.com/GDAC-Lab/mujoco-wheeled-uav-simulator (v1.1.0).
 *
 * In the simulator this runs in MATLAB or Python and talks to the physics over
 * UDP. In the browser there is no network hop: the same law runs in this file,
 * on the state read straight out of MuJoCo's sensors.
 *
 * The law is the SE(3) geometric controller the lab's rotational-control work is
 * built on: the attitude error is taken on the rotation matrix itself rather
 * than on three angles, so it has no singularity at any attitude.
 *
 * Gains and limits are the wall_demo preset's, and the mixer is
 * pinv(allocation_matrix) for this rotor geometry — both taken from the
 * simulator so the browser reproduces its behaviour rather than approximating
 * it. Regenerate them with scripts/dump_simulator_constants.py.
 */

/** wall_demo preset (configs/vehicle_params.wall_demo.json). */
export const WALL_DEMO_CONFIG = Object.freeze({
  mass: 1.0,                       // drone body + both wheels
  gravity: 9.81,
  maxRotorThrust: 20.0,
  desiredHeading: [1.0, 0.0, 0.0],
  positionGain: [3.0, 3.0, 6.0],
  velocityGain: [2.2, 2.2, 4.0],
  attitudeGain: [0.8, 0.8, 0.25],
  angularVelocityGain: [0.12, 0.12, 0.08],
  positionErrorLimitM: 1.5,
  maxTiltDeg: 35.0,
  minVerticalForceFactor: 0.25,
  // Wrench [collective, Mx, My, Mz] -> the four rotor thrusts, in the actuator
  // order of the generated model (fr, fl, br, bl).
  mixer: [
    [0.25, -2.5, -3.125, -16.666666666666668],
    [0.25, 2.5, -3.125, 16.666666666666668],
    [0.25, -2.5, 3.125, 16.666666666666668],
    [0.25, 2.5, 3.125, -16.666666666666668],
  ],
});

const DEG_TO_RAD = Math.PI / 180;

/* --------------------------------------------------------------- the law */

/**
 * One control evaluation.
 *
 * Computed with scalar locals so the 200 Hz browser physics loop allocates
 * nothing on the heap when a reusable `out` array is passed.
 *
 * @param {{position:number[], velocity:number[], angularVelocityBody:number[],
 *          rotationMatrix:number[]}} state
 *        rotationMatrix is row-major; its columns are the body axes in world.
 * @param {number[]} target  desired position, world frame
 * @param {object} config    see WALL_DEMO_CONFIG
 * @param {number[]} [out]   optional 4-element array to write rotor thrusts into
 * @returns {number[]} the four rotor thrusts, in actuator order
 */
export function computeHoverControl(state, target, config, out = new Array(config.mixer.length)) {
  const p = state.position;
  const v = state.velocity;
  const omega = state.angularVelocityBody;
  const R = state.rotationMatrix; // [r00 r01 r02 r10 r11 r12 r20 r21 r22]

  // Normalized desired heading.
  const dh = config.desiredHeading;
  let hx = dh[0], hy = dh[1], hz = dh[2];
  const hn = Math.hypot(hx, hy, hz);
  if (hn < 1e-12) {
    hx = 1; hy = 0; hz = 0;
  } else {
    hx /= hn; hy /= hn; hz /= hn;
  }

  // Saturate position-error norm so a far-away target commands a bounded pull.
  let ex = target[0] - p[0];
  let ey = target[1] - p[1];
  let ez = target[2] - p[2];
  const errLimit = config.positionErrorLimitM;
  if (errLimit > 0) {
    const en = Math.hypot(ex, ey, ez);
    if (en > errLimit) {
      const s = errLimit / en;
      ex *= s; ey *= s; ez *= s;
    }
  }

  const hoverForce = config.mass * config.gravity;
  const kp = config.positionGain;
  const kv = config.velocityGain;
  let fx = kp[0] * ex - kv[0] * v[0];
  let fy = kp[1] * ey - kv[1] * v[1];
  let fz = kp[2] * ez - kv[2] * v[2] + hoverForce;

  // Floor vertical force and cap tilt of the desired thrust.
  const maxTiltDeg = config.maxTiltDeg;
  if (maxTiltDeg > 0) {
    const minVerticalForce = config.minVerticalForceFactor * hoverForce;
    if (fz < minVerticalForce) fz = minVerticalForce;
    if (maxTiltDeg < 90) {
      const maxHorizontal = fz * Math.tan(maxTiltDeg * DEG_TO_RAD);
      const horizontal = Math.hypot(fx, fy);
      if (horizontal > maxHorizontal) {
        const s = maxHorizontal / horizontal;
        fx *= s; fy *= s;
      }
    }
  }

  // Collective is the desired force projected on the current body z-axis
  // (column 2 of R), never negative: rotors cannot pull.
  const collective = Math.max(0, fx * R[2] + fy * R[5] + fz * R[8]);

  // Desired attitude: body z along the desired force, body x as close to the
  // desired heading as that allows.
  let zx = fx, zy = fy, zz = fz;
  const zn = Math.hypot(zx, zy, zz);
  if (zn < 1e-12) {
    zx = 0; zy = 0; zz = 1;
  } else {
    zx /= zn; zy /= zn; zz /= zn;
  }

  // yDes = zDes x heading (fallback to zDes x [0, 1, 0] if nearly parallel).
  let yx = zy * hz - zz * hy;
  let yy = zz * hx - zx * hz;
  let yz = zx * hy - zy * hx;
  let yn = Math.hypot(yx, yy, yz);
  if (yn < 1e-6) {
    // cross(zDes, [0, 1, 0]) = [-zz, 0, zx]
    yx = -zz; yy = 0; yz = zx;
    yn = Math.hypot(yx, yy, yz);
  }
  if (yn < 1e-12) {
    yx = 0; yy = 1; yz = 0;
  } else {
    yx /= yn; yy /= yn; yz /= yn;
  }

  // xDes = normalize(yDes x zDes)
  let xx = yy * zz - yz * zy;
  let xy = yz * zx - yx * zz;
  let xz = yx * zy - yy * zx;
  const xn = Math.hypot(xx, xy, xz);
  if (xn < 1e-12) {
    xx = 1; xy = 0; xz = 0;
  } else {
    xx /= xn; xy /= xn; xz /= xn;
  }

  // Attitude error on SO(3): vee( (Rd^T R - R^T Rd) / 2 ).
  // Columns of Rd are (xDes, yDes, zDes); columns of R are:
  //   c0 = (R[0], R[3], R[6]), c1 = (R[1], R[4], R[7]), c2 = (R[2], R[5], R[8]).
  // (Rd^T R)_ij = col_i(Rd) . col_j(R), and (R^T Rd)_ij = col_i(R) . col_j(Rd).
  const aex = 0.5 * ((zx * R[1] + zy * R[4] + zz * R[7]) - (R[2] * yx + R[5] * yy + R[8] * yz));
  const aey = 0.5 * ((xx * R[2] + xy * R[5] + xz * R[8]) - (R[0] * zx + R[3] * zy + R[6] * zz));
  const aez = 0.5 * ((yx * R[0] + yy * R[3] + yz * R[6]) - (R[1] * xx + R[4] * xy + R[7] * xz));

  const kr = config.attitudeGain;
  const kw = config.angularVelocityGain;
  const mx = -kr[0] * aex - kw[0] * omega[0];
  const my = -kr[1] * aey - kw[1] * omega[1];
  const mz = -kr[2] * aez - kw[2] * omega[2];

  const mixer = config.mixer;
  const maxThrust = config.maxRotorThrust;
  for (let i = 0; i < mixer.length; i += 1) {
    const row = mixer[i];
    const t = row[0] * collective + row[1] * mx + row[2] * my + row[3] * mz;
    out[i] = t < 0 ? 0 : (t > maxThrust ? maxThrust : t);
  }
  return out;
}
