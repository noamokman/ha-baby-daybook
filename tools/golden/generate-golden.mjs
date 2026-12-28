#!/usr/bin/env node
/**
 * Golden-data generator for the Baby Daybook sleep-prediction port.
 *
 * Runs `predictSleepSchedule` from the unofficial `@kamilio/baby-daybook-sdk`
 * over the cases in ../../tests/golden/cases.json and writes
 * ../../tests/golden/expected.json. The Python port
 * (custom_components/baby_daybook/sleep.py) is asserted against that file
 * field-for-field, epoch millis included, by tests/test_sleep_prediction.py.
 *
 * Usage (from this directory):
 *
 *     npm install
 *     TZ=Asia/Jerusalem node generate-golden.mjs
 *
 * The time zone matters: the SDK resolves every wall clock through the local
 * zone of the Node process, exactly like the phone app does.
 */
import { readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const casesPath = resolve(here, "../../tests/golden/cases.json");
const outPath = resolve(here, "../../tests/golden/expected.json");

if ((process.env.TZ ?? "") !== "Asia/Jerusalem") {
  throw new Error(
    `run this with TZ=Asia/Jerusalem (got TZ=${process.env.TZ ?? "<unset>"})`,
  );
}

const require = createRequire(import.meta.url);

async function loadSdk() {
  const override = process.env.BABY_DAYBOOK_SDK_PATH;
  if (override) return import(override);
  try {
    return await import("@kamilio/baby-daybook-sdk");
  } catch (error) {
    throw new Error(
      "cannot load @kamilio/baby-daybook-sdk — run `npm install` here first " +
        `(or point BABY_DAYBOOK_SDK_PATH at its dist/index.js). Cause: ${error.message}`,
    );
  }
}

function sdkVersion() {
  try {
    return require("@kamilio/baby-daybook-sdk/package.json").version;
  } catch {
    return "unknown";
  }
}

function parseLocal(value) {
  if (value === null || value === undefined) return undefined;
  const millis = Date.parse(value);
  if (Number.isNaN(millis)) throw new Error(`cannot parse local time ${value}`);
  return millis;
}

function buildBaby(testCase) {
  const baby = {
    birthdayMillis: parseLocal(testCase.birthdayLocal),
    isPremature: Boolean(testCase.isPremature),
    sleepPredictionNapCount: testCase.sleepPredictionNapCount,
  };
  if (testCase.expectedBirthdayLocal) {
    baby.expectedBirthdayMillis = parseLocal(testCase.expectedBirthdayLocal);
  }
  return baby;
}

function buildActivities(testCase) {
  return testCase.activities.map((activity) => {
    const record = { type: activity.type, startMillis: parseLocal(activity.startLocal) };
    const endMillis = parseLocal(activity.endLocal);
    if (endMillis !== undefined) record.endMillis = endMillis;
    if (activity.deleted) record.deleted = true;
    if (activity.inProgress) record.inProgress = true;
    return record;
  });
}

const sdk = await loadSdk();
const cases = JSON.parse(readFileSync(casesPath, "utf8"));

const generated = cases.map((testCase) => {
  const baby = buildBaby(testCase);
  const activities = buildActivities(testCase);
  const day = parseLocal(testCase.dayLocal);
  const now = parseLocal(testCase.nowLocal);
  const prediction = sdk.predictSleepSchedule({ baby, day, activities, now });
  return {
    name: testCase.name,
    input: { baby, activities, day, now },
    result: {
      ageMonths: prediction.ageMonths,
      sampleSchedule: prediction.sampleSchedule,
      sleeps: prediction.sleeps.map((entry) => {
        const sleep = {
          kind: entry.kind,
          status: entry.status,
          startMillis: entry.startMillis,
          endMillis: entry.endMillis,
        };
        if (entry.number !== undefined) sleep.number = entry.number;
        return sleep;
      }),
    },
  };
});

const payload = {
  generatedBy: "tools/golden/generate-golden.mjs",
  sdk: `@kamilio/baby-daybook-sdk@${sdkVersion()}`,
  timeZone: "Asia/Jerusalem",
  cases: generated,
};

writeFileSync(outPath, `${JSON.stringify(payload, null, 2)}\n`, "utf8");

console.log(`wrote ${generated.length} cases to ${outPath}`);
