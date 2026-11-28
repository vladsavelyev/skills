import { CHART_STATES, type ConfigSection, RERUN_STATES, type Spec } from "../ir.ts";

export function configText(sections: ConfigSection[], extra: string[]) {
  const lines: string[] = [];
  for (const s of sections) lines.push(`${s.key} ${s.tokens.join(" ")}`);
  lines.push(...extra);
  return lines.join("\n");
}

export type ChartNames = ReturnType<typeof namesWith>;

const namesWith = (prefix: string) => ({
  run: `${prefix}Run`,
  bound: `${prefix}Bound`,
  tlc: `${prefix}TLC`,
  naturals: `${prefix}Naturals`,
  budget: `${prefix}Budget`,
  broken: `${prefix}Broken`,
  mark: `${prefix}Mark`,
});

export function chartNames(taken: Set<string>): ChartNames {
  for (let k = 0; ; k++) {
    const names = namesWith(`Chart${k || ""}`);
    if (!Object.values(names).some((name) => taken.has(name))) return names;
  }
}

export const boundRun = (module: string, n: ChartNames) =>
  [
    `---- MODULE ${n.bound} ----`,
    `EXTENDS ${module}`,
    `${n.tlc} == INSTANCE TLC`,
    `${n.naturals} == INSTANCE Naturals`,
    `${n.bound} == ${n.naturals}!<(${n.tlc}!TLCGet("distinct"), ${RERUN_STATES})`,
    `====`,
  ].join("\n");

export function chartRun({ module, variables, invariants }: Spec, tag: string, n: ChartNames) {
  const every: string[] = [];
  for (const name of invariants) every.push(`(IF ~${name} THEN {"${name}"} ELSE {}) \\cup `);
  return [
    `---- MODULE ${n.run} ----`,
    `EXTENDS ${module}`,
    `${n.tlc} == INSTANCE TLC`,
    `${n.naturals} == INSTANCE Naturals`,
    `${n.budget} == ${n.naturals}!<=(${n.tlc}!TLCGet("distinct"), ${CHART_STATES})`,
    `${n.broken} == ${every.join("")}{}`,
    `${n.mark} == ${n.broken} = {} \\/ ${n.tlc}!PrintT(<<"${tag}", <<${variables.join(", ")}>>, ${n.broken}>>)`,
    `====`,
  ].join("\n");
}
