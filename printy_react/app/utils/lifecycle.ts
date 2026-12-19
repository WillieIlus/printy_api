import type { MacroStage } from '~/types/domain'

/** The one customer-facing lifecycle. Detailed states stay below these stages. */
export const MACRO_STAGES: readonly MacroStage[] = [
  'Quote',
  'Artwork',
  'Payment',
  'Production',
  'Quality Check',
  'Delivery',
]

export function stagePosition(stage: MacroStage): number {
  return MACRO_STAGES.indexOf(stage)
}
