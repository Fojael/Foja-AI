export type VoiceLanguage = 'en-US' | 'bn-BD';

export interface VoiceLanguageOption {
  code: VoiceLanguage;
  label: string;
}

export const VOICE_LANGUAGE_OPTIONS: readonly VoiceLanguageOption[] = [
  { code: 'en-US', label: 'English (US)' },
  { code: 'bn-BD', label: 'Bangla (Bangladesh)' },
] as const;

export const VOICE_DISCLOSURE_TEXT =
  'Voice input uses your browser\'s built-in speech recognition feature. ' +
  'Audio may be transmitted to a third-party speech-recognition service and is not guaranteed to be processed locally or offline. ' +
  'Recognized text is placed in the message box for your review before sending.';

export type VoicePermissionState =
  | 'prompt'
  | 'granted'
  | 'denied'
  | 'unsupported'
  | 'unknown';

export type SpeechRecognitionErrorCode =
  | 'no-speech'
  | 'aborted'
  | 'audio-capture'
  | 'network'
  | 'not-allowed'
  | 'service-not-allowed'
  | 'bad-grammar'
  | 'language-not-supported'
  | string;

export interface SpeechRecognitionAlternativeLike {
  readonly transcript: string;
  readonly confidence: number;
}

export interface SpeechRecognitionResultLike {
  readonly isFinal: boolean;
  readonly length: number;
  item(index: number): SpeechRecognitionAlternativeLike;
  [index: number]: SpeechRecognitionAlternativeLike;
}

export interface SpeechRecognitionResultListLike {
  readonly length: number;
  item(index: number): SpeechRecognitionResultLike;
  [index: number]: SpeechRecognitionResultLike;
}

export interface SpeechRecognitionEventLike {
  readonly resultIndex: number;
  readonly results: SpeechRecognitionResultListLike;
}

export interface SpeechRecognitionErrorEventLike {
  readonly error: SpeechRecognitionErrorCode;
  readonly message?: string;
}

export interface SpeechRecognitionInstance {
  lang: string;
  continuous: boolean;
  interimResults: boolean;
  maxAlternatives: number;
  onstart: (() => void) | null;
  onresult: ((event: SpeechRecognitionEventLike) => void) | null;
  onerror: ((event: SpeechRecognitionErrorEventLike) => void) | null;
  onend: (() => void) | null;
  start(): void;
  stop(): void;
  abort(): void;
}

export type SpeechRecognitionConstructor = new () => SpeechRecognitionInstance;

export interface VoiceWindowLike {
  SpeechRecognition?: SpeechRecognitionConstructor;
  webkitSpeechRecognition?: SpeechRecognitionConstructor;
}

export interface VoiceInputState {
  isSupported: boolean;
  isRecording: boolean;
  hasConsent: boolean;
  language: VoiceLanguage;
  interimTranscript: string;
  finalTranscript: string;
  permissionState: VoicePermissionState;
  error: string | null;
}

export interface UseVoiceInputOptions {
  initialLanguage?: VoiceLanguage;
  onFinalTranscript?: (transcript: string) => void;
}

export interface UseVoiceInputReturn extends VoiceInputState {
  disclosureText: string;
  setLanguage: (language: VoiceLanguage) => void;
  acceptConsent: () => void;
  revokeConsent: () => void;
  startRecording: () => void;
  stopRecording: () => void;
  cancelRecording: () => void;
  clearError: () => void;
  clearTranscript: () => void;
}

export const TTS_LOCAL_INFO_TEXT =
  'Text-to-speech uses voices installed on your Windows device and browser. ' +
  'Available languages and voices depend on your system.';

export interface SpeechSynthesisVoiceLike {
  readonly voiceURI: string;
  readonly name: string;
  readonly lang: string;
  readonly localService: boolean;
  readonly default: boolean;
}

export interface SpeechSynthesisUtteranceLike {
  text: string;
  lang: string;
  voice: SpeechSynthesisVoiceLike | null;
  rate: number;
  pitch: number;
  volume: number;
  onstart: (() => void) | null;
  onend: (() => void) | null;
  onerror: ((event: { error?: string }) => void) | null;
}

export type SpeechSynthesisUtteranceConstructor = new (
  text?: string
) => SpeechSynthesisUtteranceLike;

export interface SpeechSynthesisLike {
  readonly speaking: boolean;
  readonly pending: boolean;
  readonly paused: boolean;
  getVoices(): SpeechSynthesisVoiceLike[];
  speak(utterance: SpeechSynthesisUtteranceLike): void;
  cancel(): void;
  addEventListener?: (type: 'voiceschanged', listener: () => void) => void;
  removeEventListener?: (type: 'voiceschanged', listener: () => void) => void;
  onvoiceschanged?: (() => void) | null;
}

export interface VoiceSynthesisWindowLike {
  speechSynthesis?: SpeechSynthesisLike;
  SpeechSynthesisUtterance?: SpeechSynthesisUtteranceConstructor;
}

export interface VoiceOutputState {
  isSupported: boolean;
  isSpeaking: boolean;
  isEnabled: boolean;
  speakingMessageId: string | null;
  availableVoices: SpeechSynthesisVoiceLike[];
  selectedVoice: SpeechSynthesisVoiceLike | null;
  selectedLanguage: VoiceLanguage;
  isLanguageAvailable: boolean;
  error: string | null;
}

export interface UseVoiceOutputOptions {
  initialLanguage?: VoiceLanguage;
}

export interface UseVoiceOutputReturn extends VoiceOutputState {
  infoText: string;
  enableSpeech: () => void;
  disableSpeech: () => void;
  speak: (text: string, messageId?: string) => boolean;
  stop: () => void;
  selectVoice: (voiceURI: string) => void;
  setLanguage: (language: VoiceLanguage) => void;
  clearError: () => void;
}
