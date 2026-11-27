import { useState, useEffect, useRef, useCallback } from 'react';
import {
  TTS_LOCAL_INFO_TEXT,
  type SpeechSynthesisLike,
  type SpeechSynthesisUtteranceConstructor,
  type SpeechSynthesisUtteranceLike,
  type SpeechSynthesisVoiceLike,
  type UseVoiceOutputOptions,
  type UseVoiceOutputReturn,
  type VoiceLanguage,
  type VoiceOutputState,
  type VoiceSynthesisWindowLike,
} from '../types/voice';

export function prepareTextForSpeech(rawText: string): string {
  if (!rawText || !rawText.trim()) {
    return '';
  }

  let text = rawText;

  // 1. Remove fenced code blocks (```...``` and ~~~...~~~) so code is not read aloud
  text = text.replace(/```[\s\S]*?```/g, ' ');
  text = text.replace(/~~~[\s\S]*?~~~/g, ' ');

  // 2. Replace Markdown images ![alt](url) with alt text (or space if empty)
  text = text.replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1');

  // 3. Replace Markdown links [label](url) with label only
  text = text.replace(/\[([^\]]+)\]\([^)]*\)/g, '$1');

  // 4. Remove bare URLs
  text = text.replace(/https?:\/\/\S+/gi, ' ');

  // 5. Remove inline code backticks while keeping readable identifiers
  text = text.replace(/`([^`]+)`/g, '$1');

  // 6. Strip raw HTML tags without rendering HTML
  text = text.replace(/<[^>]+>/g, ' ');

  // 7. Strip Markdown block/inline syntax markers
  text = text.replace(/^#{1,6}\s+/gm, '');
  text = text.replace(/^>\s?/gm, '');
  text = text.replace(/^[-*_]{3,}\s*$/gm, ' ');
  text = text.replace(/^\s*[-*+]\s+/gm, '');
  text = text.replace(/^\s*\d+\.\s+/gm, '');
  text = text.replace(/(\*\*|__|~~|\*|_)/g, '');

  // 8. Normalize whitespace
  return text.replace(/\s+/g, ' ').trim();
}

export function getSpeechSynthesisAPIs(
  win?: VoiceSynthesisWindowLike | null
): {
  synthesis: SpeechSynthesisLike;
  UtteranceCtor: SpeechSynthesisUtteranceConstructor;
} | null {
  const target: VoiceSynthesisWindowLike | undefined =
    win !== undefined
      ? win ?? undefined
      : typeof window !== 'undefined'
        ? (window as unknown as VoiceSynthesisWindowLike)
        : undefined;

  if (!target?.speechSynthesis || typeof target.SpeechSynthesisUtterance !== 'function') {
    return null;
  }

  return {
    synthesis: target.speechSynthesis,
    UtteranceCtor: target.SpeechSynthesisUtterance,
  };
}

export function findBestVoiceForLanguage(
  voices: readonly SpeechSynthesisVoiceLike[],
  language: VoiceLanguage
): SpeechSynthesisVoiceLike | null {
  if (!voices.length) {
    return null;
  }

  const targetLower = language.toLowerCase();
  const baseLang = targetLower.split('-')[0];

  const exactMatches = voices.filter((v) => v.lang.toLowerCase() === targetLower);
  if (exactMatches.length > 0) {
    return (
      exactMatches.find((v) => v.default) ??
      exactMatches.find((v) => v.localService) ??
      exactMatches[0]
    );
  }

  const prefixMatches = voices.filter((v) => {
    const vLang = v.lang.toLowerCase();
    return vLang === baseLang || vLang.startsWith(`${baseLang}-`);
  });
  if (prefixMatches.length > 0) {
    return (
      prefixMatches.find((v) => v.default) ??
      prefixMatches.find((v) => v.localService) ??
      prefixMatches[0]
    );
  }

  return null;
}

export interface VoiceOutputControllerDeps {
  windowObj?: VoiceSynthesisWindowLike | null;
  initialLanguage?: VoiceLanguage;
  onStateChange?: (state: VoiceOutputState) => void;
}

export class VoiceOutputController {
  private readonly synthesis: SpeechSynthesisLike | null;
  private readonly UtteranceCtor: SpeechSynthesisUtteranceConstructor | null;
  private readonly onStateChange?: (state: VoiceOutputState) => void;

  private activeUtterance: SpeechSynthesisUtteranceLike | null = null;
  private cancelled = false;
  private disposed = false;
  private state: VoiceOutputState;
  private readonly voicesChangedHandler = () => {
    this.refreshVoices();
  };

  constructor(deps: VoiceOutputControllerDeps = {}) {
    const apis = getSpeechSynthesisAPIs(deps.windowObj);
    this.synthesis = apis?.synthesis ?? null;
    this.UtteranceCtor = apis?.UtteranceCtor ?? null;
    this.onStateChange = deps.onStateChange;

    const initialLang: VoiceLanguage = deps.initialLanguage ?? 'en-US';
    const initialVoices = this.synthesis ? this.safeGetVoices() : [];
    const matchedVoice = findBestVoiceForLanguage(initialVoices, initialLang);

    this.state = {
      isSupported: apis !== null,
      isSpeaking: false,
      isEnabled: false, // Must default to disabled (explicit opt-in)
      speakingMessageId: null,
      availableVoices: initialVoices,
      selectedVoice: matchedVoice,
      selectedLanguage: initialLang,
      isLanguageAvailable: matchedVoice !== null,
      error: null,
    };

    if (this.synthesis) {
      if (typeof this.synthesis.addEventListener === 'function') {
        this.synthesis.addEventListener('voiceschanged', this.voicesChangedHandler);
      } else {
        this.synthesis.onvoiceschanged = this.voicesChangedHandler;
      }
    }
  }

  public getState(): VoiceOutputState {
    return {
      ...this.state,
      availableVoices: [...this.state.availableVoices],
    };
  }

  public refreshVoices(): void {
    if (this.disposed || !this.synthesis) return;
    const voices = this.safeGetVoices();
    const currentSelected = this.state.selectedVoice
      ? voices.find((v) => v.voiceURI === this.state.selectedVoice?.voiceURI) ?? null
      : null;
    const bestForLang = findBestVoiceForLanguage(voices, this.state.selectedLanguage);
    const nextVoice =
      currentSelected && this.voiceMatchesLanguage(currentSelected, this.state.selectedLanguage)
        ? currentSelected
        : bestForLang;

    this.updateState({
      availableVoices: voices,
      selectedVoice: nextVoice,
      isLanguageAvailable: nextVoice !== null,
    });
  }

  public enableSpeech(): void {
    if (this.disposed) return;
    this.updateState({ isEnabled: true, error: null });
  }

  public disableSpeech(): void {
    if (this.disposed) return;
    this.stop();
    this.updateState({ isEnabled: false });
  }

  public setLanguage(language: VoiceLanguage): void {
    if (this.disposed) return;
    const matched = findBestVoiceForLanguage(this.state.availableVoices, language);
    this.updateState({
      selectedLanguage: language,
      selectedVoice: matched,
      isLanguageAvailable: matched !== null,
      error:
        matched === null && this.state.isSupported && this.state.availableVoices.length > 0
          ? this.getUnavailableLanguageMessage(language)
          : null,
    });
  }

  public selectVoice(voiceURI: string): void {
    if (this.disposed) return;
    const found = this.state.availableVoices.find((v) => v.voiceURI === voiceURI) ?? null;
    if (!found) {
      this.updateState({ error: 'Selected speech voice is not available.' });
      return;
    }

    const vLang = found.lang.toLowerCase();
    const nextLanguage: VoiceLanguage = vLang.startsWith('bn')
      ? 'bn-BD'
      : vLang.startsWith('en')
        ? 'en-US'
        : this.state.selectedLanguage;

    this.updateState({
      selectedVoice: found,
      selectedLanguage: nextLanguage,
      isLanguageAvailable: true,
      error: null,
    });
  }

  public clearError(): void {
    this.updateState({ error: null });
  }

  public speak(text: string, messageId?: string): boolean {
    if (this.disposed) return false;

    if (!this.state.isSupported || !this.synthesis || !this.UtteranceCtor) {
      this.updateState({
        isSpeaking: false,
        speakingMessageId: null,
        error: 'Text-to-speech is not supported in this browser.',
      });
      return false;
    }

    if (!this.state.isEnabled) {
      this.updateState({
        error: 'Text-to-speech is disabled. Enable speech output before playing a message.',
      });
      return false;
    }

    // Re-check voices in case voices loaded asynchronously before voiceschanged
    if (this.state.availableVoices.length === 0) {
      this.refreshVoices();
    }

    // Enforce explicit language availability (never pretend English is Bangla)
    const voiceForLang =
      this.state.selectedVoice &&
      this.voiceMatchesLanguage(this.state.selectedVoice, this.state.selectedLanguage)
        ? this.state.selectedVoice
        : findBestVoiceForLanguage(this.state.availableVoices, this.state.selectedLanguage);

    if (!voiceForLang) {
      this.updateState({
        isSpeaking: false,
        speakingMessageId: null,
        isLanguageAvailable: false,
        error: this.getUnavailableLanguageMessage(this.state.selectedLanguage),
      });
      return false;
    }

    const prepared = prepareTextForSpeech(text);
    if (!prepared) {
      this.updateState({
        isSpeaking: false,
        speakingMessageId: null,
        error: 'There is no readable text in this message.',
      });
      return false;
    }

    // Stop any previous utterance before starting a new one
    this.cancelActiveSpeech(true);
    this.cancelled = false;

    const utterance = new this.UtteranceCtor(prepared);
    utterance.lang = voiceForLang.lang || this.state.selectedLanguage;
    utterance.voice = voiceForLang;
    this.activeUtterance = utterance;

    this.updateState({
      isSpeaking: true,
      speakingMessageId: messageId ?? null,
      selectedVoice: voiceForLang,
      isLanguageAvailable: true,
      error: null,
    });

    utterance.onstart = () => {
      if (this.disposed || this.activeUtterance !== utterance) return;
      this.updateState({
        isSpeaking: true,
        speakingMessageId: messageId ?? null,
        error: null,
      });
    };

    utterance.onend = () => {
      if (this.disposed || this.activeUtterance !== utterance) return;
      this.cleanupUtterance(utterance);
      this.updateState({
        isSpeaking: false,
        speakingMessageId: null,
      });
    };

    utterance.onerror = (event: { error?: string }) => {
      if (this.disposed || this.activeUtterance !== utterance) return;
      const errCode = event?.error ?? '';
      this.cleanupUtterance(utterance);

      if (this.cancelled || errCode === 'canceled' || errCode === 'interrupted') {
        this.updateState({
          isSpeaking: false,
          speakingMessageId: null,
        });
        return;
      }

      this.updateState({
        isSpeaking: false,
        speakingMessageId: null,
        error: 'Speech playback failed. Please check your Windows audio and speech settings.',
      });
    };

    try {
      this.synthesis.speak(utterance);
      return true;
    } catch {
      this.cleanupUtterance(utterance);
      this.updateState({
        isSpeaking: false,
        speakingMessageId: null,
        error: 'Unable to start speech playback.',
      });
      return false;
    }
  }

  public stop(): void {
    if (this.disposed) return;
    this.cancelActiveSpeech(true);
    this.updateState({
      isSpeaking: false,
      speakingMessageId: null,
    });
  }

  public dispose(): void {
    this.disposed = true;
    this.cancelActiveSpeech(true);
    if (this.synthesis) {
      if (typeof this.synthesis.removeEventListener === 'function') {
        this.synthesis.removeEventListener('voiceschanged', this.voicesChangedHandler);
      } else if (this.synthesis.onvoiceschanged === this.voicesChangedHandler) {
        this.synthesis.onvoiceschanged = null;
      }
    }
  }

  private cancelActiveSpeech(markCancelled: boolean): void {
    if (markCancelled) {
      this.cancelled = true;
    }
    if (this.activeUtterance) {
      this.cleanupUtterance(this.activeUtterance);
    }
    if (this.synthesis) {
      try {
        this.synthesis.cancel();
      } catch {
        // Ignore cancel errors during teardown
      }
    }
  }

  private cleanupUtterance(utterance: SpeechSynthesisUtteranceLike): void {
    utterance.onstart = null;
    utterance.onend = null;
    utterance.onerror = null;
    if (this.activeUtterance === utterance) {
      this.activeUtterance = null;
    }
  }

  private safeGetVoices(): SpeechSynthesisVoiceLike[] {
    if (!this.synthesis) return [];
    try {
      return this.synthesis.getVoices() ?? [];
    } catch {
      return [];
    }
  }

  private voiceMatchesLanguage(
    voice: SpeechSynthesisVoiceLike,
    language: VoiceLanguage
  ): boolean {
    const base = language.toLowerCase().split('-')[0];
    const vLang = voice.lang.toLowerCase();
    return vLang === language.toLowerCase() || vLang === base || vLang.startsWith(`${base}-`);
  }

  private getUnavailableLanguageMessage(language: VoiceLanguage): string {
    if (language === 'bn-BD') {
      return 'No Bangla (bn-BD) speech voice is installed in your Windows/browser environment.';
    }
    return `No speech voice for ${language} is installed in your Windows/browser environment.`;
  }

  private updateState(partial: Partial<VoiceOutputState>): void {
    if (this.disposed) return;
    this.state = { ...this.state, ...partial };
    this.onStateChange?.(this.getState());
  }
}

export function useVoiceOutput(options: UseVoiceOutputOptions = {}): UseVoiceOutputReturn {
  const controllerRef = useRef<VoiceOutputController | null>(null);
  if (!controllerRef.current) {
    controllerRef.current = new VoiceOutputController({
      initialLanguage: options.initialLanguage,
    });
  }

  const [state, setState] = useState<VoiceOutputState>(() =>
    controllerRef.current!.getState()
  );

  useEffect(() => {
    const controller = new VoiceOutputController({
      initialLanguage: options.initialLanguage,
      onStateChange: setState,
    });
    controllerRef.current = controller;
    setState(controller.getState());

    return () => {
      controller.dispose();
    };
  }, [options.initialLanguage]);

  const enableSpeech = useCallback(() => {
    controllerRef.current?.enableSpeech();
  }, []);

  const disableSpeech = useCallback(() => {
    controllerRef.current?.disableSpeech();
  }, []);

  const speak = useCallback((text: string, messageId?: string) => {
    return controllerRef.current?.speak(text, messageId) ?? false;
  }, []);

  const stop = useCallback(() => {
    controllerRef.current?.stop();
  }, []);

  const selectVoice = useCallback((voiceURI: string) => {
    controllerRef.current?.selectVoice(voiceURI);
  }, []);

  const setLanguage = useCallback((language: VoiceLanguage) => {
    controllerRef.current?.setLanguage(language);
  }, []);

  const clearError = useCallback(() => {
    controllerRef.current?.clearError();
  }, []);

  return {
    ...state,
    infoText: TTS_LOCAL_INFO_TEXT,
    enableSpeech,
    disableSpeech,
    speak,
    stop,
    selectVoice,
    setLanguage,
    clearError,
  };
}
