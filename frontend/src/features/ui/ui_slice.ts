import { createSlice, nanoid, PayloadAction } from "@reduxjs/toolkit";
import { AppDispatch, RootState } from "../../store/store";
import { ActiveSheet, UiState } from "./interfaces";
import {
  forgetToastAction,
  registerToastAction,
  runToastAction,
  ToastItem,
  ToastVariant,
} from "./toast";
import { persistTheme, readStoredTheme, ThemePreference } from "./theme";

// Il tempo di leggere una conferma di due parole e non uno di più. I toast
// con un'azione dentro passano una durata loro: quelli vanno letti davvero.
const DEFAULT_TOAST_DURATION = 2500;

const initialState: UiState = {
  theme: readStoredTheme(),
  sheet: null,
  toasts: [],
};

// Preferenze locali, navigazione modale e feedback: stato di sola interfaccia,
// senza controparte sul BE. La persistenza sta nel reducer come già fa
// profile_slice con token e username.
const uiSlice = createSlice({
  name: "ui",
  initialState,
  reducers: {
    setTheme: (state, action: PayloadAction<ThemePreference>) => {
      state.theme = action.payload;
      persistTheme(action.payload);
    },
    openSheet: (state, action: PayloadAction<ActiveSheet>) => {
      state.sheet = action.payload;
    },
    closeSheet: (state) => {
      state.sheet = null;
    },
    pushToast: (state, action: PayloadAction<ToastItem>) => {
      state.toasts.push(action.payload);
    },
    dismissToast: (state, action: PayloadAction<string>) => {
      state.toasts = state.toasts.filter(
        (toast) => toast.id !== action.payload,
      );
    },
  },
  extraReducers: (builder) => {
    // Eliminato il movimento, il suo sheet si chiude nello stesso momento in
    // cui sparisce dalla lista. Prima restava aperto per un attimo: lo sheet
    // host non lo trovava più in memoria, lo richiedeva al server per id e il
    // server rispondeva 404 ("risorsa non trovata") su un'eliminazione riuscita.
    // Il tipo è scritto per esteso per non importare le transazioni qui (le
    // transazioni importano già questo slice).
    builder.addMatcher(
      (action): action is PayloadAction<string> =>
        action.type === "transazioni/deleteTransaction/fulfilled",
      (state, action) => {
        const sheet = state.sheet;
        if (
          sheet &&
          (sheet.name === "transactionDetail" ||
            sheet.name === "newTransaction") &&
          sheet.transactionId !== undefined &&
          String(sheet.transactionId) === String(action.payload)
        ) {
          state.sheet = null;
        }
      },
    );
  },
});

export const {
  setTheme,
  openSheet,
  closeSheet,
  pushToast,
  dismissToast,
} = uiSlice.actions;

export interface ShowToastOptions {
  variant: ToastVariant;
  title: string;
  meta?: string;
  /** Etichetta e callback dell'azione ("Annulla", "Riprova"). */
  action?: { label: string; onPress: () => void };
  duration?: number;
}

/**
 * Mostra un toast. La callback dell'azione non entra nello store — non è
 * serializzabile: viene registrata a parte e ritrovata per id.
 */
export const showToast =
  (options: ShowToastOptions) =>
  (dispatch: AppDispatch): string => {
    const id = nanoid();

    if (options.action) registerToastAction(id, options.action.onPress);

    dispatch(
      pushToast({
        id,
        variant: options.variant,
        title: options.title,
        meta: options.meta,
        actionLabel: options.action?.label,
        duration: options.duration ?? DEFAULT_TOAST_DURATION,
      }),
    );

    return id;
  };

/** Esegue l'azione del toast e lo chiude. */
export const triggerToastAction =
  (id: string) =>
  (dispatch: AppDispatch): void => {
    runToastAction(id);
    dispatch(dismissToast(id));
  };

/** Chiude un toast senza eseguirne l'azione (scadenza o tap sulla X). */
export const closeToast =
  (id: string) =>
  (dispatch: AppDispatch): void => {
    forgetToastAction(id);
    dispatch(dismissToast(id));
  };

export const selectTheme = (state: RootState) => state.ui.theme;


export const selectActiveSheet = (state: RootState) => state.ui.sheet;

export const selectToasts = (state: RootState) => state.ui.toasts;

export default uiSlice.reducer;
