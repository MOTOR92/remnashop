import type { GatewayFieldSpec } from "@entities/gateways/api";

const PEM_FIELD_KEYS = new Set(["private_key", "public_key"]);
const MAX_CURRENCY_LENGTH = 10;

/** Drops characters the field can never legitimately contain, so typing and pasting both stay clean. */
export function sanitizeFieldValue(field: GatewayFieldSpec, value: string): string {
  if (field.kind === "number") return value.replace(/\D/g, "");
  if (field.kind === "amount") return value.replace(",", ".").replace(/[^\d.]/g, "");
  if (field.key === "currency") {
    return value.replace(/[^A-Za-z]/g, "").toUpperCase().slice(0, MAX_CURRENCY_LENGTH);
  }
  if (PEM_FIELD_KEYS.has(field.key)) return value.replace(/[\r\n]/g, "");
  return value.replace(/\s/g, "");
}

// whole units up to 9999 ("100.00" is whole too), or two decimals where the default (the lowest
// allowed) has a fraction; `lowest` null: the currency is being changed, the server decides
export function isAmountValid(value: string, lowest: number | null): boolean {
  if (!/^\d{1,4}(\.\d{1,2})?$/.test(value)) return false;
  if (lowest === null) return Number(value) > 0;
  return (!Number.isInteger(lowest) || Number.isInteger(Number(value))) && Number(value) >= lowest;
}

export function inputModeFor(field: GatewayFieldSpec): "numeric" | "decimal" | "text" | "url" {
  if (field.kind === "number") return "numeric";
  if (field.kind === "amount") return "decimal";
  return field.kind === "url" ? "url" : "text";
}
