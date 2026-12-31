import {
  ANGLES,
  CAMERA_AMPLITUDES,
  CAMERA_MOTIONS,
  CAMERA_SPEEDS,
  LENSES,
  LIGHT_QUALITIES,
  SHOT_SIZES,
  type Beat,
} from '../types/storyboard'

const NAMES: Record<string, string> = {
  ECU: 'Extreme close-up',
  CU: 'Close-up',
  MCU: 'Medium close-up',
  MS: 'Medium',
  MLS: 'Medium long',
  WS: 'Wide',
  EWS: 'Extreme wide',
  eye: 'Eye level',
  dutch: 'Dutch tilt',
  ots: 'Over the shoulder',
  pov: 'Point of view',
  tele: 'Telephoto',
  practical: 'Lamps in the scene',
  static: 'Still',
  shake_slight: 'Slight shake',
  shake_strong: 'Strong shake',
  roll_cw: 'Roll clockwise',
  roll_ccw: 'Roll anticlockwise',
}

function nameOf(value: string): string {
  const words = value.replace(/_/g, ' ')
  return NAMES[value] ?? words[0].toUpperCase() + words.slice(1)
}

type CameraField =
  | 'shot_size'
  | 'angle'
  | 'lens'
  | 'light_quality'
  | 'camera_motion'
  | 'camera_amplitude'
  | 'camera_speed'

const setting = (field: CameraField, label: string, values: readonly string[]) => ({
  field,
  label,
  options: values.map((value) => ({ value, name: nameOf(value) })),
})

/** The camera settings of a beat, in the order they are shown. */
export const CAMERA_SETTINGS = [
  setting('shot_size', 'Shot size', SHOT_SIZES),
  setting('angle', 'Angle', ANGLES),
  setting('lens', 'Lens', LENSES),
  setting('light_quality', 'Light', LIGHT_QUALITIES),
  setting('camera_motion', 'Camera move', ['static', ...CAMERA_MOTIONS.filter((m) => m !== 'static')]),
  setting('camera_amplitude', 'How far', CAMERA_AMPLITUDES),
  setting('camera_speed', 'Speed', CAMERA_SPEEDS),
]

/** How far and how fast mean nothing while the camera is still. */
export function settingIsOff(beat: Beat, field: CameraField): boolean {
  return (
    (field === 'camera_amplitude' || field === 'camera_speed') &&
    (!beat.camera_motion || beat.camera_motion === 'static')
  )
}
