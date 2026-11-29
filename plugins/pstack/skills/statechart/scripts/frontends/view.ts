import { type CheckedView, checked, list, show, type Value, type Vars } from "../ir.ts";

type Json = boolean | number | string | Json[] | { [key: string]: Json };

const quoted = (j: object) => list(Object.keys(j).map((k) => JSON.stringify(k))) || "none";

type Words = { missing: (key: string, keys: string) => string; text: (keys: string) => string };

const strict = (j: { [key: string]: Json }, words: Words) =>
  new Proxy(j, {
    get(target, key, receiver) {
      if (key === Symbol.toPrimitive)
        return () => {
          throw new Error(words.text(quoted(target)));
        };
      if (typeof key === "string" && key !== "toJSON" && !(key in target))
        throw new Error(words.missing(JSON.stringify(key), quoted(target)));
      return Reflect.get(target, key, receiver);
    },
  });

const STATE: Words = {
  missing: (key, keys) =>
    `The view read the variable ${key}, which the model does not have. Its variables are ${keys}.`,
  text: (keys) => `The view turned the state into text. Read its variables, ${keys}, instead.`,
};

const FUNCTION: Words = {
  missing: (key, keys) =>
    `The view read the key ${key} of a function or record whose keys are ${keys}. When a key can be missing, ask with the in operator first.`,
  text: (keys) =>
    `The view turned a function or record into text. Read its keys, ${keys}, instead.`,
};

const projected = new WeakMap<object, Json>();

export const json = (v: Value): Json => {
  if (typeof v !== "object") return v;
  if (v.kind === "model") return v.name;
  let j = projected.get(v);
  if (j === undefined) {
    if (v.kind === "interval") {
      const members: Json[] = [];
      for (let k = v.lo; k <= v.hi; k++) members.push(k);
      j = members;
    } else if (v.kind === "set") {
      const members: Json[] = [];
      for (const m of v.members) members.push(json(m));
      j = members;
    } else {
      const fields: [string, Json][] = [];
      const keyOf = new Map<string, Value>();
      for (let i = 0; i < v.keys.length; i++) {
        const k = json(v.keys[i]);
        const name = typeof k === "object" ? JSON.stringify(k) : String(k);
        const other = keyOf.get(name);
        if (other !== undefined)
          throw new Error(
            `The function ${show(v)} has the keys ${show(other)} and ${show(v.keys[i])}, which the view would both read as ${JSON.stringify(name)}. Give its keys names that differ as text, or draw the chart without --view.`,
          );
        keyOf.set(name, v.keys[i]);
        fields.push([name, json(v.values[i])]);
      }
      j = strict(Object.fromEntries(fields), FUNCTION);
    }
    projected.set(v, j);
  }
  return j;
};

const projectedVars = new WeakMap<Vars, { [name: string]: Json }>();

const jsonVars = (vars: Vars) => {
  let j = projectedVars.get(vars);
  if (j === undefined) {
    const fields: [string, Json][] = [];
    for (const [name, v] of Object.entries(vars)) fields.push([name, json(v)]);
    j = strict(Object.fromEntries(fields), STATE);
    projectedVars.set(vars, j);
  }
  return j;
};

const THEME_COLORS = ["blue", "orange", "purple", "yellow", "teal", "tan", "pink"];

const isFunction = (v: unknown): v is (...args: unknown[]) => unknown => typeof v === "function";

const isPlainObject = (v: unknown): v is { [key: string]: unknown } => {
  if (typeof v !== "object" || v === null) return false;
  const proto = Object.getPrototypeOf(v);
  return proto === Object.prototype || proto === null;
};

const isString = (v: unknown) => typeof v === "string";

const VIEW_EXPORTS = ["state", "step", "group", "colors", "title"];

type Inspect = (value: unknown, options: { breakLength: number }) => string;

export function checkView(
  view: { readonly [name: string]: unknown },
  inspect: Inspect,
): CheckedView {
  const literal = (v: unknown) =>
    typeof v === "string" ? JSON.stringify(v) : inspect(v, { breakLength: Infinity });
  const extra: string[] = [];
  for (const name of Object.keys(view)) if (!VIEW_EXPORTS.includes(name)) extra.push(name);
  if (extra.length)
    throw new Error(
      `The view exports ${list(extra)}, which the command does not read. Export only ${list(VIEW_EXPORTS)}.`,
    );
  const wrong: string[] = [];
  const pick = <T>(name: string, kind: string, fits: (v: unknown) => v is T) => {
    const v = view[name];
    if (v === undefined || fits(v)) return v;
    wrong.push(`${name} must be ${kind}`);
    return undefined;
  };
  const state = pick("state", "a function", isFunction);
  const step = pick("step", "a function", isFunction);
  const group = pick("group", "a function", isFunction);
  const exported = pick("colors", "a plain object", isPlainObject);
  const title = pick("title", "a string", isString);
  if (wrong.length) throw new Error(`The view's ${list(wrong)}.`);
  if (group !== undefined && exported === undefined)
    throw new Error("The view exports group() but no colors. Give each group a color in colors.");
  const colors: { [group: string]: string } = Object.create(null);
  const bad: string[] = [];
  for (const [name, color] of Object.entries(exported ?? {})) {
    if (typeof color === "string" && THEME_COLORS.includes(color)) colors[name] = color;
    else bad.push(`${JSON.stringify(name)} the color ${literal(color)}`);
  }
  if (bad.length)
    throw new Error(
      `The view's colors give ${list(bad)}. Give each group ${list(THEME_COLORS, "or")}.`,
    );
  const named =
    group &&
    ((vars: Vars) => {
      const g = group(jsonVars(vars));
      if (g !== undefined && !Object.hasOwn(colors, typeof g === "symbol" ? g : String(g)))
        throw new Error(
          `The view's group() returned ${literal(g)}, which colors does not name. Give each group a color in colors.`,
        );
      return g;
    });
  return {
    state: state && ((vars: Vars) => state(jsonVars(vars))),
    step:
      step &&
      ((action: string, from: Vars, to: Vars) => step(action, jsonVars(from), jsonVars(to))),
    group: named,
    colors,
    title,
    [checked]: true,
  };
}
