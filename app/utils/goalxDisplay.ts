type Point = { x: number; y: number; z: number }
type DisplayInput = {
  points: Point[]; measuredPoints: Point[]; goalPoint: Point | null
  goalX: number | null; goalCenterY: number | null; goalFaceX?: number
}

/** FootballX build_goalx: normalize to RL, then project DID's front-facing goal input.
 * Display only: saved estimates, official metrics and export coordinates stay unchanged.
 */
export function goalxDisplayGeometry(input: DisplayInput) {
  const finite = (p: Point) => [p.x, p.y, p.z].every(Number.isFinite)
  const source = input.points.filter(finite)
  const measured = input.measuredPoints.filter(finite)
  const framing = source.length >= 2 ? source : measured
  const goalX = input.goalX ?? input.goalPoint?.x ?? (framing.at(-1) && framing[0]
    ? (framing.at(-1)!.x > framing[0].x ? 105 : 0) : 0)
  const rotate = goalX > 52.5
  const transform = (p: Point): Point => rotate ? { x: 105 - p.x, y: 68 - p.y, z: p.z } : { ...p }
  const centerY = rotate ? 68 - (input.goalCenterY ?? 34) : input.goalCenterY ?? 34
  let points = source.map(transform)
  let goalPoint = input.goalPoint && finite(input.goalPoint) ? transform(input.goalPoint) : null
  if (points.length >= 2 && input.goalFaceX != null && Number.isFinite(input.goalFaceX)
    && input.goalFaceX >= 83 && input.goalFaceX <= 464) {
    const lateral = (input.goalFaceX - 83) / 381 * 7.32 - 3.66
    const shiftY = centerY - lateral - points.at(-1)!.y
    points = points.map((p, i) => ({ ...p, y: p.y + shiftY * i / (points.length - 1) }))
    goalPoint = { ...points.at(-1)! }
  }
  return { points, measuredPoints: measured.map(transform), goalPoint,
    goalX: rotate ? 105 - goalX : goalX, goalCenterY: centerY }
}
