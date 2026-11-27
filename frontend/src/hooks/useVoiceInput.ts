import { useState, useEffect, useRef, useCallback } from 'react';
import {
  VOICE_DISCLOSURE_TEXT,
  type SpeechRecognitionConstructor,
  type SpeechRecognitionErrorCode,
  type SpeechRecognitionErrorEventLike,
  type SpeechRecognitionEventLike,
  type SpeechRecognitionInstance,
  type UseVoiceInputOptions,
  type UseVoiceInputReturn,
  type VoiceInputState,
  type VoiceLanguage,
  type VoicePermissionState,
  type VoiceWindowLike,
} from '../types/voice';

export function getSpeechRecognitionConstructor(
  win?: VoiceWindowLike | null
): SpeechRecognitionConstructor | null {
  const target: VoiceWindowLike | undefined =
    win !== undefined
      ? win ?? undefined
      : typeof window !== 'undefined'
        ? (window as unknown as VoiceWindowLike)
        : undefined;

  if (!target) {
    return null;
  }

  const ctor = target.SpeechRecognition ?? target.webkitSpeechRecognition;
  return typeof ctor === 'function' ? ctor : null;
}

export function mapSpeechErrorToMessage(
  code: SpeechRecognitionErrorCode,
  language: VoiceLanguage
): string {
  switch (code) {
    case 'not-allowed':
    case 'service-not-allowed':
      return 'Microphone permission was denied. Allow microphone access in your browser settings to use voice input.';
    case 'no-speech':
      return 'No speech was detected. Please try speaking again.';
    case 'audio-capture':
      return 'No microphone was found or audio capture failed.';
    case 'network':
      return 'Speech recognition failed due to a network error.';
    case 'language-not-supported':
      return `Selected voice language (${language}) is not supported by your browser or speech service.`;
    case 'aborted':
      return 'Voice recognition was stopped.';
    default:
      return 'Voice recognition failed. Please try again or type your message.';
  }
}

export interface VoiceInputControllerDeps {
  windowObj?: VoiceWindowLike | null;
  permissionsQuery?: ((name: string) => Promise<{ state: string }>) | null;
  initialLanguage?: VoiceLanguage;
  onStateChange?: (state: VoiceInputState) => void;
  onFinalTranscript?: (transcript: string) => void;
}

export class VoiceInputController {
  private readonly recognitionCtor: SpeechRecognitionConstructor | null;
  private readonly permissionsQuery: ((name: string) => Promise<{ state: string }>) | null;
  private readonly onStateChange?: (state: VoiceInputState) => void;
  private readonly onFinalTranscript?: (transcript: string) => void;

  private recognition: SpeechRecognitionInstance | null = null;
  private cancelled = false;
  private disposed = false;
  private finalizedEmitted = false;
  private state: VoiceInputState;

  constructor(deps: VoiceInputControllerDeps = {}) {
    this.recognitionCtor = getSpeechRecognitionConstructor(deps.windowObj);
    this.permissionsQuery = deps.permissionsQuery ?? getDefaultPermissionsQuery();
    this.onStateChange = deps.onStateChange;
    this.onFinalTranscript = deps.onFinalTranscript;

    this.state = {
      isSupported: this.recognitionCtor !== null,
      isRecording: false,
      hasConsent: false,
      language: deps.initialLanguage ?? 'en-US',
      interimTranscript: '',
      finalTranscript: '',
      permissionState: this.recognitionCtor !== null ? 'unknown' : 'unsupported',
      error: null,
    };
  }

  public getState(): VoiceInputState {
    return { ...this.state };
  }

  public async probePermissionState(): Promise<VoicePermissionState> {
    if (!this.state.isSupported) {
      this.updateState({ permissionState: 'unsupported' });
      return 'unsupported';
    }
    if (!this.permissionsQuery) {
      return this.state.permissionState;
    }
    try {
      const status = await this.permissionsQuery('microphone');
      if (this.disposed) return this.state.permissionState;
      const mapped: VoicePermissionState =
        status.state === 'granted' || status.state === 'denied' || status.state === 'prompt'
          ? status.state
          : 'unknown';
      this.updateState({ permissionState: mapped });
      return mapped;
    } catch {
      return this.state.permissionState;
    }
  }

  public setLanguage(language: VoiceLanguage): void {
    this.updateState({ language });
  }

  public acceptConsent(): void {
    this.updateState({ hasConsent: true, error: null });
  }

  public revokeConsent(): void {
    if (this.state.isRecording) {
      this.cancelRecording();
    }
    this.updateState({ hasConsent: false });
  }

  public clearError(): void {
    this.updateState({ error: null });
  }

  public clearTranscript(): void {
    this.updateState({ interimTranscript: '', finalTranscript: '' });
  }

  public startRecording(): void {
    if (this.disposed) return;

    if (!this.state.isSupported || !this.recognitionCtor) {
      this.updateState({
        isRecording: false,
        permissionState: 'unsupported',
        error: 'Voice input is not supported in this browser. Please type your message.',
      });
      return;
    }

    if (!this.state.hasConsent) {
      this.updateState({
        error: 'Please accept the voice-processing disclosure before starting voice input.',
      });
      return;
    }

    // Prevent duplicate recognition sessions
    if (this.state.isRecording || this.recognition !== null) {
      return;
    }

    this.cancelled = false;
    this.finalizedEmitted = false;

    let instance: SpeechRecognitionInstance;
    try {
      instance = new this.recognitionCtor();
    } catch {
      this.updateState({
        isRecording: false,
        error: 'Unable to initialize browser speech recognition.',
      });
      return;
    }

    instance.lang = this.state.language;
    instance.continuous = false;
    instance.interimResults = true;
    instance.maxAlternatives = 1;

    this.recognition = instance;
    this.updateState({
      isRecording: true,
      interimTranscript: '',
      finalTranscript: '',
      error: null,
    });

    instance.onstart = () => {
      if (this.disposed || this.recognition !== instance) return;
      this.updateState({
        isRecording: true,
        permissionState: 'granted',
        error: null,
      });
    };

    instance.onresult = (event: SpeechRecognitionEventLike) => {
      if (this.disposed || this.cancelled || this.recognition !== instance) return;

      const finalParts: string[] = [];
      const interimParts: string[] = [];

      for (let i = 0; i < event.results.length; i++) {
        const result = event.results[i];
        const text = result?.[0]?.transcript ?? '';
        if (!text) continue;
        if (result.isFinal) {
          finalParts.push(text.trim());
        } else {
          interimParts.push(text.trim());
        }
      }

      const finalTranscript = finalParts.filter(Boolean).join(' ').trim();
      const interimTranscript = interimParts.filter(Boolean).join(' ').trim();

      this.updateState({
        finalTranscript,
        interimTranscript,
      });
    };

    instance.onerror = (event: SpeechRecognitionErrorEventLike) => {
      if (this.disposed || this.recognition !== instance) return;

      const isPermissionError =
        event.error === 'not-allowed' || event.error === 'service-not-allowed';

      // Intentional cancel triggers 'aborted' in Web Speech API; do not surface as an error
      if (this.cancelled && event.error === 'aborted') {
        this.cleanupInstance(instance);
        this.updateState({
          isRecording: false,
          interimTranscript: '',
          finalTranscript: '',
        });
        return;
      }

      this.cleanupInstance(instance);
      this.updateState({
        isRecording: false,
        interimTranscript: '',
        permissionState: isPermissionError ? 'denied' : this.state.permissionState,
        error: mapSpeechErrorToMessage(event.error, this.state.language),
      });
    };

    instance.onend = () => {
      if (this.disposed) return;
      if (this.recognition === instance) {
        this.cleanupInstance(instance);
      }

      if (this.cancelled) {
        this.updateState({
          isRecording: false,
          interimTranscript: '',
          finalTranscript: '',
        });
        return;
      }

      const finalText = this.state.finalTranscript.trim();
      this.updateState({
        isRecording: false,
        interimTranscript: '',
        finalTranscript: finalText,
      });

      if (finalText && !this.finalizedEmitted) {
        this.finalizedEmitted = true;
        this.onFinalTranscript?.(finalText);
      }
    };

    try {
      instance.start();
    } catch {
      this.cleanupInstance(instance);
      this.updateState({
        isRecording: false,
        interimTranscript: '',
        error: 'Failed to start microphone recognition.',
      });
    }
  }

  public stopRecording(): void {
    if (this.disposed || !this.recognition) return;
    try {
      this.recognition.stop();
    } catch {
      this.cleanupInstance(this.recognition);
      this.updateState({ isRecording: false, interimTranscript: '' });
    }
  }

  public cancelRecording(): void {
    this.cancelled = true;
    const active = this.recognition;
    this.updateState({
      isRecording: false,
      interimTranscript: '',
      finalTranscript: '',
      error: null,
    });
    if (active) {
      try {
        active.abort();
      } catch {
        // Ignore abort errors during teardown
      }
      this.cleanupInstance(active);
    }
  }

  public dispose(): void {
    this.disposed = true;
    this.cancelled = true;
    const active = this.recognition;
    if (active) {
      try {
        active.abort();
      } catch {
        // Ignore abort errors on unmount
      }
      this.cleanupInstance(active);
    }
  }

  private cleanupInstance(instance: SpeechRecognitionInstance): void {
    instance.onstart = null;
    instance.onresult = null;
    instance.onerror = null;
    instance.onend = null;
    if (this.recognition === instance) {
      this.recognition = null;
    }
  }

  private updateState(partial: Partial<VoiceInputState>): void {
    if (this.disposed) return;
    this.state = { ...this.state, ...partial };
    this.onStateChange?.(this.getState());
  }
}

function getDefaultPermissionsQuery(): ((name: string) => Promise<{ state: string }>) | null {
  if (
    typeof navigator !== 'undefined' &&
    navigator.permissions &&
    typeof navigator.permissions.query === 'function'
  ) {
    return (name: string) => navigator.permissions.query({ name: name as PermissionName });
  }
  return null;
}

export function useVoiceInput(options: UseVoiceInputOptions = {}): UseVoiceInputReturn {
  const onFinalRef = useRef(options.onFinalTranscript);
  onFinalRef.current = options.onFinalTranscript;

  const controllerRef = useRef<VoiceInputController | null>(null);
  if (!controllerRef.current) {
    controllerRef.current = new VoiceInputController({
      initialLanguage: options.initialLanguage,
      onFinalTranscript: (text) => onFinalRef.current?.(text),
    });
  }

  const [state, setState] = useState<VoiceInputState>(() =>
    controllerRef.current!.getState()
  );

  useEffect(() => {
    const controller = new VoiceInputController({
      initialLanguage: options.initialLanguage,
      onStateChange: setState,
      onFinalTranscript: (text) => onFinalRef.current?.(text),
    });
    controllerRef.current = controller;
    setState(controller.getState());
    void controller.probePermissionState();

    return () => {
      controller.dispose();
    };
  }, [options.initialLanguage]);

  const setLanguage = useCallback((lang: VoiceLanguage) => {
    controllerRef.current?.setLanguage(lang);
  }, []);

  const acceptConsent = useCallback(() => {
    controllerRef.current?.acceptConsent();
  }, []);

  const revokeConsent = useCallback(() => {
    controllerRef.current?.revokeConsent();
  }, []);

  const startRecording = useCallback(() => {
    controllerRef.current?.startRecording();
  }, []);

  const stopRecording = useCallback(() => {
    controllerRef.current?.stopRecording();
  }, []);

  const cancelRecording = useCallback(() => {
    controllerRef.current?.cancelRecording();
  }, []);

  const clearError = useCallback(() => {
    controllerRef.current?.clearError();
  }, []);

  const clearTranscript = useCallback(() => {
    controllerRef.current?.clearTranscript();
  }, []);

  return {
    ...state,
    disclosureText: VOICE_DISCLOSURE_TEXT,
    setLanguage,
    acceptConsent,
    revokeConsent,
    startRecording,
    stopRecording,
    cancelRecording,
    clearError,
    clearTranscript,
  };
}
