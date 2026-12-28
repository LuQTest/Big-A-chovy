export type BoardPrefs = { mainBoard: boolean; chinext: boolean };

export function inBoard(code: string, prefs: BoardPrefs) {
  if (/^(300|301)\d{3}$/.test(code)) return prefs.chinext;
  return prefs.mainBoard && /^(600|601|603|605|000|001|002|003)\d{3}$/.test(code);
}
