import { test, describe, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  MessageComposer,
  appendTranscriptToDraft,
} from '../src/components/Chat/MessageComposer';
import {
  VoiceInputController,
  getSpeechRecognitionConstructor,
} from '../src/hooks/useVoiceInput';
import {
  VOICE_DISCLOSURE_TEXT,
  VOICE_LANGUAGE_OPTIONS,
  type SpeechRecognitionErrorEventLike,
  type SpeechRecognitionEventLike,
  type SpeechRecognitionInstance,
  type SpeechRecognitionResultLike,
  type SpeechRecognitionResultListLike,
  type VoiceInputState,
  type VoiceWindowLike,
} from '../src/types/voice';

class MockSpeechRecognition implements SpeechRecognitionInstance {
  public static instances: MockSpeechRecognition[] = [];

  public lang = '';
  public continuous = true;
  public interimResults = false;
  public maxAlternatives = 1;
  public onstart: (() => void) | null = null;
  public onresult: ((event: SpeechRecognitionEventLike) => void) | null = null;
  public onerror: ((event: SpeechRecognitionErrorEventLike) => void) | null = null;
  public onend: (() => void) | null = null;

  public startCalls = 0;
  public stopCalls = 0;
  public abortCalls = 0;

  constructor() {
    MockSpeechRecognition.instances.push(this);
  }

  public start(): void {
    this.startCalls += 1;
  }

  public stop(): void {
    this.stopCalls += 1;
    this.onend?.();
  }

  public abort(): void {
    this.abortCalls += 1;
  }

  public emitStart(): void {
    this.onstart?.();
  }

  public emitResults(items: Array<{ transcript: string; isFinal: boolean }>): void {
    const resultObjects: SpeechRecognitionResultLike[] = items.map((item) => {
      const alt = { transcript: item.transcript, confidence: 0.95 };
      return {
        isFinal: item.isFinal,
        length: 1,
        item: () => alt,
        0: alt,
      };
    });

    const resultsList = {
      length: resultObjects.length,
      item: (idx: number) => resultObjects[idx],
    } as unknown as SpeechRecognitionResultListLike;

    resultObjects.forEach((res, idx) => {
      (resultsList as Record<number, SpeechRecognitionResultLike>)[idx] = res;
    });

    this.onresult?.({ resultIndex: 0, results: resultsList });
  }

  public emitError(error: string, message?: string): void {
    this.onerror?.({ error, message });
  }

  public emitEnd(): void {
    this.onend?.();
  }
}

describe('Foja AI - Phase 2.5.1 Voice Input Core', () => {
  let originalFetch: typeof globalThis.fetch;
  let fetchCalled = false;

  beforeEach(() => {
    MockSpeechRecognition.instances = [];
    originalFetch = globalThis.fetch;
    fetchCalled = false;
    globalThis.fetch = (async () => {
      fetchCalled = true;
      throw new Error('Voice input must never make network/chatApi requests');
    }) as typeof globalThis.fetch;
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  test('1. Unsupported browser is handled safely without crashing', () => {
    const emptyWin: VoiceWindowLike = {};
    assert.equal(getSpeechRecognitionConstructor(emptyWin), null);

    const states: VoiceInputState[] = [];
    const controller = new VoiceInputController({
      windowObj: emptyWin,
      onStateChange: (s) => states.push(s),
    });

    assert.equal(controller.getState().isSupported, false);
    assert.equal(controller.getState().permissionState, 'unsupported');

    controller.acceptConsent();
    controller.startRecording();

    const state = controller.getState();
    assert.equal(state.isRecording, false);
    assert.ok(state.error && state.error.toLowerCase().includes('not supported'));
    assert.equal(MockSpeechRecognition.instances.length, 0);
  });

  test('2. Explicit consent is required before recording and not persisted across sessions', () => {
    const win: VoiceWindowLike = { webkitSpeechRecognition: MockSpeechRecognition };
    const controller1 = new VoiceInputController({ windowObj: win });

    assert.equal(controller1.getState().isSupported, true);
    assert.equal(controller1.getState().hasConsent, false);
    assert.ok(VOICE_DISCLOSURE_TEXT.includes('third-party'));
    assert.ok(VOICE_DISCLOSURE_TEXT.includes('not guaranteed'));

    // Attempt to record without consent
    controller1.startRecording();
    assert.equal(controller1.getState().isRecording, false);
    assert.equal(MockSpeechRecognition.instances.length, 0);
    assert.ok(controller1.getState().error?.toLowerCase().includes('disclosure'));

    // Accept consent in session 1
    controller1.acceptConsent();
    assert.equal(controller1.getState().hasConsent, true);

    // New session controller must NOT inherit persisted consent
    const controller2 = new VoiceInputController({ windowObj: win });
    assert.equal(controller2.getState().hasConsent, false);
  });

  test('3. Recognition starts only after consent and explicit user action', () => {
    const win: VoiceWindowLike = { SpeechRecognition: MockSpeechRecognition };
    const controller = new VoiceInputController({ windowObj: win });

    assert.equal(MockSpeechRecognition.instances.length, 0);
    controller.acceptConsent();
    assert.equal(MockSpeechRecognition.instances.length, 0);

    controller.startRecording();
    assert.equal(MockSpeechRecognition.instances.length, 1);
    const rec = MockSpeechRecognition.instances[0];
    assert.equal(rec.startCalls, 1);
    assert.equal(rec.continuous, false);
    assert.equal(rec.interimResults, true);
  });

  test('4. Interim and final transcript handling', () => {
    const win: VoiceWindowLike = { SpeechRecognition: MockSpeechRecognition };
    const controller = new VoiceInputController({ windowObj: win });
    controller.acceptConsent();
    controller.startRecording();

    const rec = MockSpeechRecognition.instances[0];
    rec.emitStart();
    assert.equal(controller.getState().isRecording, true);
    assert.equal(controller.getState().permissionState, 'granted');

    rec.emitResults([{ transcript: 'Hello Foja', isFinal: false }]);
    assert.equal(controller.getState().interimTranscript, 'Hello Foja');
    assert.equal(controller.getState().finalTranscript, '');

    rec.emitResults([
      { transcript: 'Hello Foja', isFinal: true },
      { transcript: 'explain TypeScript', isFinal: false },
    ]);
    assert.equal(controller.getState().finalTranscript, 'Hello Foja');
    assert.equal(controller.getState().interimTranscript, 'explain TypeScript');
  });

  test('5. Stop preserves finalized transcript', () => {
    const win: VoiceWindowLike = { SpeechRecognition: MockSpeechRecognition };
    const emitted: string[] = [];
    const controller = new VoiceInputController({
      windowObj: win,
      onFinalTranscript: (t) => emitted.push(t),
    });
    controller.acceptConsent();
    controller.startRecording();

    const rec = MockSpeechRecognition.instances[0];
    rec.emitStart();
    rec.emitResults([{ transcript: 'Summarize my notes', isFinal: true }]);
    controller.stopRecording();

    assert.equal(rec.stopCalls, 1);
    assert.equal(controller.getState().isRecording, false);
    assert.equal(controller.getState().interimTranscript, '');
    assert.equal(controller.getState().finalTranscript, 'Summarize my notes');
    assert.deepEqual(emitted, ['Summarize my notes']);
  });

  test('6. Cancel aborts recognition and discards session transcript', () => {
    const win: VoiceWindowLike = { SpeechRecognition: MockSpeechRecognition };
    const emitted: string[] = [];
    const controller = new VoiceInputController({
      windowObj: win,
      onFinalTranscript: (t) => emitted.push(t),
    });
    controller.acceptConsent();
    controller.startRecording();

    const rec = MockSpeechRecognition.instances[0];
    rec.emitStart();
    rec.emitResults([{ transcript: 'Secret draft', isFinal: true }]);
    controller.cancelRecording();

    // Simulate browser firing 'aborted' error and 'end' after abort()
    rec.emitError('aborted');
    rec.emitEnd();

    assert.equal(rec.abortCalls, 1);
    assert.equal(controller.getState().isRecording, false);
    assert.equal(controller.getState().interimTranscript, '');
    assert.equal(controller.getState().finalTranscript, '');
    assert.equal(controller.getState().error, null);
    assert.deepEqual(emitted, []);
  });

  test('7. Permission-denied error updates permissionState and resets recording', () => {
    const win: VoiceWindowLike = { SpeechRecognition: MockSpeechRecognition };
    const controller = new VoiceInputController({ windowObj: win });
    controller.acceptConsent();
    controller.startRecording();

    const rec = MockSpeechRecognition.instances[0];
    rec.emitError('not-allowed');

    const state = controller.getState();
    assert.equal(state.isRecording, false);
    assert.equal(state.permissionState, 'denied');
    assert.ok(state.error?.toLowerCase().includes('permission'));
  });

  test('8. No-speech and network errors reset recording safely', () => {
    const win: VoiceWindowLike = { SpeechRecognition: MockSpeechRecognition };
    const controller = new VoiceInputController({ windowObj: win });
    controller.acceptConsent();

    controller.startRecording();
    MockSpeechRecognition.instances[0].emitError('no-speech');
    assert.equal(controller.getState().isRecording, false);
    assert.ok(controller.getState().error?.toLowerCase().includes('no speech'));

    controller.startRecording();
    MockSpeechRecognition.instances[1].emitError('network');
    assert.equal(controller.getState().isRecording, false);
    assert.ok(controller.getState().error?.toLowerCase().includes('network'));
  });

  test('9. Unexpected recognition termination (onend) cleans up safely', () => {
    const win: VoiceWindowLike = { SpeechRecognition: MockSpeechRecognition };
    const controller = new VoiceInputController({ windowObj: win });
    controller.acceptConsent();
    controller.startRecording();

    const rec = MockSpeechRecognition.instances[0];
    rec.emitStart();
    rec.emitResults([{ transcript: 'Partial phrase', isFinal: false }]);
    rec.emitEnd();

    assert.equal(controller.getState().isRecording, false);
    assert.equal(controller.getState().interimTranscript, '');

    // Subsequent session can start cleanly
    controller.startRecording();
    assert.equal(MockSpeechRecognition.instances.length, 2);
  });

  test('10. Duplicate start calls are prevented while session is active', () => {
    const win: VoiceWindowLike = { SpeechRecognition: MockSpeechRecognition };
    const controller = new VoiceInputController({ windowObj: win });
    controller.acceptConsent();

    controller.startRecording();
    controller.startRecording();
    controller.startRecording();

    assert.equal(MockSpeechRecognition.instances.length, 1);
    assert.equal(MockSpeechRecognition.instances[0].startCalls, 1);
  });

  test('11. Unmount / dispose aborts active recognition and detaches handlers', () => {
    const win: VoiceWindowLike = { SpeechRecognition: MockSpeechRecognition };
    let callbackCount = 0;
    const controller = new VoiceInputController({
      windowObj: win,
      onStateChange: () => {
        callbackCount += 1;
      },
    });
    controller.acceptConsent();
    controller.startRecording();

    const rec = MockSpeechRecognition.instances[0];
    const countBeforeDispose = callbackCount;
    controller.dispose();

    assert.equal(rec.abortCalls, 1);
    assert.equal(rec.onstart, null);
    assert.equal(rec.onresult, null);
    assert.equal(rec.onerror, null);
    assert.equal(rec.onend, null);

    // Late events after unmount do not trigger state updates
    rec.emitEnd();
    assert.equal(callbackCount, countBeforeDispose);
  });

  test('12. Language configuration supports en-US and bn-BD', () => {
    assert.deepEqual(
      VOICE_LANGUAGE_OPTIONS.map((o) => o.code),
      ['en-US', 'bn-BD']
    );

    const win: VoiceWindowLike = { SpeechRecognition: MockSpeechRecognition };
    const controller = new VoiceInputController({ windowObj: win });
    controller.acceptConsent();

    controller.setLanguage('bn-BD');
    controller.startRecording();
    assert.equal(MockSpeechRecognition.instances[0].lang, 'bn-BD');

    // Unsupported language error surfaces gracefully
    MockSpeechRecognition.instances[0].emitError('language-not-supported');
    assert.ok(controller.getState().error?.includes('bn-BD'));
  });

  test('13. Existing composer text is preserved and not overwritten by hook', () => {
    const win: VoiceWindowLike = { SpeechRecognition: MockSpeechRecognition };
    let composerDraft = 'Existing draft: ';

    const controller = new VoiceInputController({
      windowObj: win,
      onFinalTranscript: (transcript) => {
        composerDraft = composerDraft
          ? `${composerDraft.trimEnd()} ${transcript}`
          : transcript;
      },
    });

    controller.acceptConsent();
    controller.startRecording();
    const rec = MockSpeechRecognition.instances[0];
    rec.emitStart();
    rec.emitResults([{ transcript: 'please review this', isFinal: true }]);
    controller.stopRecording();

    assert.equal(composerDraft, 'Existing draft: please review this');
  });

  test('14. No automatic chat submission or network requests occur', () => {
    const win: VoiceWindowLike = { SpeechRecognition: MockSpeechRecognition };
    const controller = new VoiceInputController({ windowObj: win });
    controller.acceptConsent();
    controller.startRecording();

    const rec = MockSpeechRecognition.instances[0];
    rec.emitStart();
    rec.emitResults([{ transcript: 'Send this automatically?', isFinal: true }]);
    controller.stopRecording();

    assert.equal(fetchCalled, false);
    assert.equal(controller.getState().finalTranscript, 'Send this automatically?');
  });
});

describe('Foja AI - Phase 2.5.2 Microphone UI Integration', () => {
  let originalWindow: typeof globalThis.window;

  beforeEach(() => {
    MockSpeechRecognition.instances = [];
    originalWindow = globalThis.window;
  });

  afterEach(() => {
    globalThis.window = originalWindow;
  });

  test('1. Microphone control and language selector render when supported', () => {
    globalThis.window = {
      SpeechRecognition: MockSpeechRecognition,
    } as unknown as Window & typeof globalThis;

    const html = renderToStaticMarkup(
      React.createElement(MessageComposer, {
        onSend: () => {},
        isLoading: false,
      })
    );

    assert.ok(html.includes('aria-label="Start voice input"'));
    assert.ok(html.includes('aria-label="Voice input language"'));
    assert.ok(html.includes('value="en-US"'));
    assert.ok(html.includes('value="bn-BD"'));
    assert.ok(!html.includes('Mic unavailable'));
  });

  test('2. Unsupported browser hides mic button and shows unavailable explanation', () => {
    globalThis.window = {} as unknown as Window & typeof globalThis;

    const html = renderToStaticMarkup(
      React.createElement(MessageComposer, {
        onSend: () => {},
        isLoading: false,
      })
    );

    assert.ok(!html.includes('aria-label="Start voice input"'));
    assert.ok(html.includes('aria-label="Voice input unavailable in this browser"'));
    assert.ok(html.includes('Mic unavailable'));
    assert.ok(html.includes('Voice input is unsupported in this browser.'));
  });

  test('3. Loading state disables microphone and language controls cleanly', () => {
    globalThis.window = {
      SpeechRecognition: MockSpeechRecognition,
    } as unknown as Window & typeof globalThis;

    const html = renderToStaticMarkup(
      React.createElement(MessageComposer, {
        onSend: () => {},
        isLoading: true,
      })
    );

    assert.match(html, /<button[^>]*disabled=""[^>]*class="composer-mic-btn"/);
    assert.match(html, /<select[^>]*disabled=""[^>]*class="voice-lang-select"/);
    assert.match(html, /<button[^>]*disabled=""[^>]*class="composer-send-btn disabled"/);
  });

  test('4. Consent acceptance alone does not start recording; separate click starts it', () => {
    const win: VoiceWindowLike = { SpeechRecognition: MockSpeechRecognition };
    const controller = new VoiceInputController({ windowObj: win });

    // Clicking mic without consent is blocked
    controller.startRecording();
    assert.equal(MockSpeechRecognition.instances.length, 0);

    // Accepting consent alone does NOT start recording
    controller.acceptConsent();
    assert.equal(controller.getState().hasConsent, true);
    assert.equal(controller.getState().isRecording, false);
    assert.equal(MockSpeechRecognition.instances.length, 0);

    // Explicit second mic click starts recording
    controller.startRecording();
    assert.equal(MockSpeechRecognition.instances.length, 1);
    assert.equal(MockSpeechRecognition.instances[0].startCalls, 1);
  });

  test('5. Stop appends finalized text to existing draft with sensible spacing and allows editing', () => {
    assert.equal(appendTranscriptToDraft('', 'hello world'), 'hello world');
    assert.equal(appendTranscriptToDraft('Draft:', 'hello world'), 'Draft: hello world');
    assert.equal(appendTranscriptToDraft('Draft: ', 'hello world'), 'Draft: hello world');
    assert.equal(appendTranscriptToDraft('Line 1\n', 'Line 2'), 'Line 1\nLine 2');
    assert.equal(appendTranscriptToDraft('Keep me', '   '), 'Keep me');

    const win: VoiceWindowLike = { SpeechRecognition: MockSpeechRecognition };
    let composerDraft = 'Please explain';
    const sentMessages: string[] = [];

    const controller = new VoiceInputController({
      windowObj: win,
      onFinalTranscript: (transcript) => {
        composerDraft = appendTranscriptToDraft(composerDraft, transcript);
      },
    });

    controller.acceptConsent();
    controller.startRecording();
    const rec = MockSpeechRecognition.instances[0];
    rec.emitStart();
    rec.emitResults([{ transcript: 'FastAPI dependency injection', isFinal: true }]);
    controller.stopRecording();

    assert.equal(composerDraft, 'Please explain FastAPI dependency injection');
    // Voice input never auto-submits
    assert.equal(sentMessages.length, 0);

    // User edits the draft and submits manually
    composerDraft = `${composerDraft} with examples`;
    sentMessages.push(composerDraft.trim());
    assert.deepEqual(sentMessages, ['Please explain FastAPI dependency injection with examples']);
  });

  test('6. Cancel and recognition errors preserve existing composer draft', () => {
    const win: VoiceWindowLike = { SpeechRecognition: MockSpeechRecognition };
    let composerDraft = 'My original typed draft';

    const controller = new VoiceInputController({
      windowObj: win,
      onFinalTranscript: (transcript) => {
        composerDraft = appendTranscriptToDraft(composerDraft, transcript);
      },
    });

    controller.acceptConsent();
    controller.startRecording();
    const rec1 = MockSpeechRecognition.instances[0];
    rec1.emitStart();
    rec1.emitResults([{ transcript: 'Discarded speech', isFinal: true }]);
    controller.cancelRecording();
    rec1.emitError('aborted');
    rec1.emitEnd();

    assert.equal(composerDraft, 'My original typed draft');

    // Recognition error also preserves draft
    controller.startRecording();
    const rec2 = MockSpeechRecognition.instances[1];
    rec2.emitError('network');
    assert.equal(composerDraft, 'My original typed draft');
    assert.ok(controller.getState().error?.toLowerCase().includes('network'));
  });

  test('7. Changing language updates subsequent recognition configuration', () => {
    const win: VoiceWindowLike = { SpeechRecognition: MockSpeechRecognition };
    const controller = new VoiceInputController({ windowObj: win });
    controller.acceptConsent();

    controller.setLanguage('bn-BD');
    controller.startRecording();
    assert.equal(MockSpeechRecognition.instances[0].lang, 'bn-BD');
    controller.cancelRecording();

    controller.setLanguage('en-US');
    controller.startRecording();
    assert.equal(MockSpeechRecognition.instances[1].lang, 'en-US');
  });
});
