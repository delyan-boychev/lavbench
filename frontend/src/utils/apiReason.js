/**
 * The translated text of a machine refusal reason, filled from the fields sent with it;
 * without a reason, the server's English `detail`.
 * @param {(key: string, options?: object) => string} t
 * @param {{ reason?: string, detail?: string } & Record<string, unknown>} fields
 */
export function reasonText(t, fields) {
  if (fields.reason) {
    return t(`api_reasons.${fields.reason}`, { ...fields, defaultValue: fields.detail ?? '' });
  }
  return fields.detail ?? '';
}
