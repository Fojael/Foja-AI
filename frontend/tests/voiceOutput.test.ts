import { test, describe, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { Header } from '../src/components/Layout/Header';
import { MessageBubble } from '../src/components/Chat/MessageBubble';
import { ChatArea } from '../src/components/Chat/ChatArea';
import type { ConversationDetail, MessageRead } from '../src/types/chat';
import {
  VoiceOutputController,
  findBestVoiceForLanguage,
  prepareTextForSpeech,
} from '../src/hooks/useVoiceOutput';
import {
  TTS_LOCAL_INFO_TEXT,
  type SpeechSynthesisLike,
  type SpeechSynthesisUtteranceLike,
  type SpeechSynthesisVoiceLike,
  type UseVoiceOutputReturn,
  type VoiceOutputState,
  type VoiceSynthesisWindowLike,
} from '../src/types/voice';

class MockSpeechSynthesisUtterance implements SpeechSynthesisUtteranceLike {
  public text: string;
  public lang = '';
  public voice: SpeechSynthesisVoiceLike | null = null;
  public rate = 1;
  public pitch = 1;
  public volume = 1;
  public onstart: (() => void) | null = null;
  public onend: (() => void) | null = null;
  public onerror: ((event: { error?: string }) => void) | null = null;

  constructor(text = '') {
    this.text = text;
  }
}

class MockSpeechSynthesis implements SpeechSynthesisLike {
  public speaking = false;
  public pending = false;
  public paused = false;
  public voices: SpeechSynthesisVoiceLike[] = [];
  public spokenUtterances: MockSpeechSynthesisUtterance[] = [];
  public cancelCalls = 0;
  public onvoiceschanged: (() => void) | null = null;
  private listeners = new Set<() => void>();

  constructor(initialVoices: SpeechSynthesisVoiceLike[] = []) {
    this.voices = initialVoices;
  }

  public getVoices(): SpeechSynthesisVoiceLike[] {
    return this.voices;
  }

  public speak(utterance: SpeechSynthesisUtteranceLike): void {
    this.speaking = true;
    this.spokenUtterances.push(utterance as MockSpeechSynthesisUtterance);
    utterance.onstart?.();
  }

  public cancel(): void {
    this.cancelCalls += 1;
    this.speaking = false;
    this.pending = false;
  }

  public addEventListener(_type: 'voiceschanged', listener: () => void): void {
    this.listeners.add(listener);
  }

  public removeEventListener(_type: 'voiceschanged', listener: () => void): void {
    this.listeners.delete(listener);
  }

  public emitVoicesChanged(newVoices: SpeechSynthesisVoiceLike[]): void {
    this.voices = newVoices;
    for (const listener of this.listeners) {
      listener();
    }
    this.onvoiceschanged?.();
  }

  public listenerCount(): number {
    return this.listeners.size;
  }
}

const EN_VOICE: SpeechSynthesisVoiceLike = {
  voiceURI: 'Microsoft David - English (United States)',
  name: 'Microsoft David - English (United States)',
  lang: 'en-US',
  localService: true,
  default: true,
};

const BN_VOICE: SpeechSynthesisVoiceLike = {
  voiceURI: 'Microsoft Tanishaa - Bangla (Bangladesh)',
  name: 'Microsoft Tanishaa - Bangla (Bangladesh)',
  lang: 'bn-BD',
  localService: true,
  default: false,
};

describe('Foja AI - Phase 2.5.3 Text-to-Speech Core', () => {
  let originalFetch: typeof globalThis.fetch;
  let fetchCalled = false;

  beforeEach(() => {
    originalFetch = globalThis.fetch;
    fetchCalled = false;
    globalThis.fetch = (async () => {
      fetchCalled = true;
      throw new Error('TTS must never transmit text to external or backend services');
    }) as typeof globalThis.fetch;
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  test('1. Unsupported browser handles missing speechSynthesis gracefully', () => {
    const emptyWin: VoiceSynthesisWindowLike = {};
    const controller = new VoiceOutputController({ windowObj: emptyWin });

    assert.equal(controller.getState().isSupported, false);
    assert.equal(controller.getState().isEnabled, false);

    controller.enableSpeech();
    const ok = controller.speak('Hello world', 'msg-1');
    assert.equal(ok, false);
    assert.equal(controller.getState().isSpeaking, false);
    assert.ok(controller.getState().error?.toLowerCase().includes('not supported'));
  });

  test('2. Defaults to disabled (explicit opt-in) and never calls network', () => {
    const synth = new MockSpeechSynthesis([EN_VOICE]);
    const win: VoiceSynthesisWindowLike = {
      speechSynthesis: synth,
      SpeechSynthesisUtterance: MockSpeechSynthesisUtterance,
    };
    const controller = new VoiceOutputController({ windowObj: win });

    assert.equal(controller.getState().isEnabled, false);
    assert.ok(TTS_LOCAL_INFO_TEXT.includes('Windows'));

    // Cannot speak while disabled
    const blocked = controller.speak('Hello Foja', 'msg-1');
    assert.equal(blocked, false);
    assert.equal(synth.spokenUtterances.length, 0);

    // Enable and speak
    controller.enableSpeech();
    assert.equal(controller.getState().isEnabled, true);
    const allowed = controller.speak('Hello Foja', 'msg-1');
    assert.equal(allowed, true);
    assert.equal(synth.spokenUtterances.length, 1);
    assert.equal(fetchCalled, false);
  });

  test('3. Speak, stop, onend, and overlapping utterance cancellation', () => {
    const synth = new MockSpeechSynthesis([EN_VOICE]);
    const win: VoiceSynthesisWindowLike = {
      speechSynthesis: synth,
      SpeechSynthesisUtterance: MockSpeechSynthesisUtterance,
    };
    const controller = new VoiceOutputController({ windowObj: win });
    controller.enableSpeech();

    // Start first utterance
    controller.speak('First response', 'msg-1');
    assert.equal(controller.getState().isSpeaking, true);
    assert.equal(controller.getState().speakingMessageId, 'msg-1');
    const firstUtt = synth.spokenUtterances[0];

    // Starting second utterance must cancel first before speaking
    controller.speak('Second response', 'msg-2');
    assert.ok(synth.cancelCalls >= 2);
    assert.equal(firstUtt.onend, null);
    assert.equal(controller.getState().isSpeaking, true);
    assert.equal(controller.getState().speakingMessageId, 'msg-2');

    // Finish second utterance
    const secondUtt = synth.spokenUtterances[1];
    secondUtt.onend?.();
    assert.equal(controller.getState().isSpeaking, false);
    assert.equal(controller.getState().speakingMessageId, null);

    // Manual stop
    controller.speak('Third response', 'msg-3');
    assert.equal(controller.getState().isSpeaking, true);
    controller.stop();
    assert.equal(controller.getState().isSpeaking, false);
    assert.equal(controller.getState().speakingMessageId, null);
  });

  test('4. Playback errors reset speaking state safely', () => {
    const synth = new MockSpeechSynthesis([EN_VOICE]);
    const win: VoiceSynthesisWindowLike = {
      speechSynthesis: synth,
      SpeechSynthesisUtterance: MockSpeechSynthesisUtterance,
    };
    const controller = new VoiceOutputController({ windowObj: win });
    controller.enableSpeech();
    controller.speak('Test audio error', 'msg-err');

    const utt = synth.spokenUtterances[0];
    utt.onerror?.({ error: 'audio-busy' });

    assert.equal(controller.getState().isSpeaking, false);
    assert.equal(controller.getState().speakingMessageId, null);
    assert.ok(controller.getState().error?.toLowerCase().includes('failed'));
  });

  test('5. Unmount / dispose stops speech and removes voiceschanged listener', () => {
    const synth = new MockSpeechSynthesis([EN_VOICE]);
    const win: VoiceSynthesisWindowLike = {
      speechSynthesis: synth,
      SpeechSynthesisUtterance: MockSpeechSynthesisUtterance,
    };
    let updates = 0;
    const controller = new VoiceOutputController({
      windowObj: win,
      onStateChange: () => {
        updates += 1;
      },
    });

    assert.equal(synth.listenerCount(), 1);
    controller.enableSpeech();
    controller.speak('Speaking before unmount', 'msg-u');

    const updatesBeforeDispose = updates;
    controller.dispose();

    assert.equal(synth.listenerCount(), 0);
    assert.equal(synth.speaking, false);
    synth.emitVoicesChanged([EN_VOICE, BN_VOICE]);
    assert.equal(updates, updatesBeforeDispose);
  });

  test('6. Asynchronous voiceschanged updates availableVoices and selectedVoice', () => {
    const synth = new MockSpeechSynthesis([]);
    const win: VoiceSynthesisWindowLike = {
      speechSynthesis: synth,
      SpeechSynthesisUtterance: MockSpeechSynthesisUtterance,
    };
    const states: VoiceOutputState[] = [];
    const controller = new VoiceOutputController({
      windowObj: win,
      onStateChange: (s) => states.push(s),
    });

    assert.equal(controller.getState().availableVoices.length, 0);
    assert.equal(controller.getState().isLanguageAvailable, false);

    synth.emitVoicesChanged([EN_VOICE, BN_VOICE]);

    const latest = controller.getState();
    assert.equal(latest.availableVoices.length, 2);
    assert.equal(latest.selectedVoice?.voiceURI, EN_VOICE.voiceURI);
    assert.equal(latest.isLanguageAvailable, true);
  });

  test('7. Missing Bangla voice reports unavailable and refuses English fallback', () => {
    const synth = new MockSpeechSynthesis([EN_VOICE]);
    const win: VoiceSynthesisWindowLike = {
      speechSynthesis: synth,
      SpeechSynthesisUtterance: MockSpeechSynthesisUtterance,
    };
    const controller = new VoiceOutputController({ windowObj: win });
    controller.enableSpeech();

    controller.setLanguage('bn-BD');
    assert.equal(controller.getState().isLanguageAvailable, false);
    assert.equal(controller.getState().selectedVoice, null);
    assert.ok(controller.getState().error?.includes('Bangla'));

    const ok = controller.speak('স্বাগতম', 'msg-bn');
    assert.equal(ok, false);
    assert.equal(synth.spokenUtterances.length, 0);

    // Once a Bangla voice is installed/loaded, Bangla playback succeeds
    synth.emitVoicesChanged([EN_VOICE, BN_VOICE]);
    assert.equal(controller.getState().isLanguageAvailable, true);
    assert.equal(controller.getState().selectedVoice?.voiceURI, BN_VOICE.voiceURI);
    assert.equal(controller.speak('স্বাগতম', 'msg-bn-2'), true);
    assert.equal(synth.spokenUtterances[0].lang, 'bn-BD');
  });

  test('8. selectVoice selects from available voices and rejects unknown URI', () => {
    const synth = new MockSpeechSynthesis([EN_VOICE, BN_VOICE]);
    const win: VoiceSynthesisWindowLike = {
      speechSynthesis: synth,
      SpeechSynthesisUtterance: MockSpeechSynthesisUtterance,
    };
    const controller = new VoiceOutputController({ windowObj: win });

    controller.selectVoice(BN_VOICE.voiceURI);
    assert.equal(controller.getState().selectedVoice?.voiceURI, BN_VOICE.voiceURI);
    assert.equal(controller.getState().selectedLanguage, 'bn-BD');

    controller.selectVoice('non-existent-voice');
    assert.ok(controller.getState().error?.toLowerCase().includes('not available'));
    assert.equal(findBestVoiceForLanguage([EN_VOICE], 'bn-BD'), null);
  });

  test('9. prepareTextForSpeech cleans Markdown, code blocks, links, HTML, and preserves original', () => {
    const original =
      '## Summary\n' +
      'Use **FastAPI** with `uvicorn`! See [the docs](https://fastapi.tiangolo.com) ' +
      'and visit https://example.com/raw-url.\n' +
      '```python\nprint("do not read this code")\n```\n' +
      '> Note: *important* <b>detail</b>\n' +
      '- Item one\n' +
      '1. Step two';

    const snapshot = original;
    const prepared = prepareTextForSpeech(original);

    assert.equal(original, snapshot);
    assert.ok(!prepared.includes('##'));
    assert.ok(!prepared.includes('**'));
    assert.ok(!prepared.includes('`'));
    assert.ok(!prepared.includes('https://'));
    assert.ok(!prepared.includes('do not read this code'));
    assert.ok(!prepared.includes('<b>'));
    assert.ok(prepared.includes('Summary'));
    assert.ok(prepared.includes('Use FastAPI with uvicorn!'));
    assert.ok(prepared.includes('See the docs'));
    assert.ok(prepared.includes('Note: important detail'));
    assert.ok(prepared.includes('Item one'));
    assert.ok(prepared.includes('Step two'));

    assert.equal(prepareTextForSpeech('   \n\t  '), '');
    assert.equal(prepareTextForSpeech('```js\nconst x = 1;\n```'), '');
  });
});

function createVoiceOutputBridge(
  controller: VoiceOutputController,
  overrides: Partial<UseVoiceOutputReturn> = {}
): UseVoiceOutputReturn {
  const state = controller.getState();
  return {
    ...state,
    enableSpeech: () => controller.enableSpeech(),
    disableSpeech: () => controller.disableSpeech(),
    setLanguage: (lang) => controller.setLanguage(lang),
    selectVoice: (uri) => controller.selectVoice(uri),
    speak: (text, messageId) => controller.speak(text, messageId),
    stop: () => controller.stop(),
    clearError: () => controller.clearError(),
    infoText: TTS_LOCAL_INFO_TEXT,
    ...overrides,
  };
}

describe('Phase 2.5.4 Text-to-Speech Chat UI Integration', () => {
  const userMessage: MessageRead = {
    id: 'msg-user-1',
    conversation_id: 'conv-1',
    role: 'user',
    content: 'Hello Foja, explain FastAPI.',
    model: null,
    created_at: '2026-11-27T12:00:00Z',
  };

  const assistantMessage: MessageRead = {
    id: 'msg-assistant-1',
    conversation_id: 'conv-1',
    role: 'assistant',
    content: '## FastAPI\nFastAPI is a **modern** Python web framework.',
    model: 'qwen2.5:7b',
    created_at: '2026-11-27T12:00:05Z',
  };

  const assistantMessage2: MessageRead = {
    id: 'msg-assistant-2',
    conversation_id: 'conv-1',
    role: 'assistant',
    content: 'Second response ready for playback.',
    model: 'qwen2.5:7b',
    created_at: '2026-11-27T12:00:10Z',
  };

  const conversation: ConversationDetail = {
    id: 'conv-1',
    title: 'Voice Output Chat',
    created_at: '2026-11-27T12:00:00Z',
    updated_at: '2026-11-27T12:00:10Z',
    messages: [userMessage, assistantMessage, assistantMessage2],
  };

  test('10. TTS defaults to disabled in Header and MessageBubble, and enabling never auto-plays', () => {
    const synth = new MockSpeechSynthesis([EN_VOICE, BN_VOICE]);
    const controller = new VoiceOutputController({
      windowObj: {
        speechSynthesis: synth,
        SpeechSynthesisUtterance: MockSpeechSynthesisUtterance,
      },
    });

    const disabledBridge = createVoiceOutputBridge(controller);
    assert.equal(disabledBridge.isEnabled, false);

    const headerDisabledHtml = renderToStaticMarkup(
      React.createElement(Header, {
        title: 'Foja AI',
        onToggleSidebar: () => {},
        onNewChat: () => {},
        isSidebarOpen: true,
        voiceOutput: disabledBridge,
      })
    );
    assert.ok(headerDisabledHtml.includes('Enable Speech'));
    assert.ok(headerDisabledHtml.includes('aria-pressed="false"'));
    assert.ok(!headerDisabledHtml.includes('aria-label="Speech output language"'));

    const bubbleDisabledHtml = renderToStaticMarkup(
      React.createElement(MessageBubble, {
        message: assistantMessage,
        ttsSupported: disabledBridge.isSupported,
        ttsEnabled: disabledBridge.isEnabled,
        ttsLanguageAvailable: disabledBridge.isLanguageAvailable,
      })
    );
    assert.ok(!bubbleDisabledHtml.includes('btn-msg-tts'));

    controller.enableSpeech();
    assert.equal(synth.spokenUtterances.length, 0);

    const enabledBridge = createVoiceOutputBridge(controller);
    const headerEnabledHtml = renderToStaticMarkup(
      React.createElement(Header, {
        title: 'Foja AI',
        onToggleSidebar: () => {},
        onNewChat: () => {},
        isSidebarOpen: true,
        voiceOutput: enabledBridge,
      })
    );
    assert.ok(headerEnabledHtml.includes('Speech On'));
    assert.ok(headerEnabledHtml.includes('aria-pressed="true"'));
    assert.ok(headerEnabledHtml.includes('aria-label="Speech output language"'));
    assert.ok(headerEnabledHtml.includes('tts-voice-select'));
    assert.ok(headerEnabledHtml.includes(EN_VOICE.name));
    assert.equal(synth.spokenUtterances.length, 0);
  });

  test('11. Listen plays only the selected assistant message, Stop cancels, and user messages never have Listen', () => {
    const synth = new MockSpeechSynthesis([EN_VOICE]);
    const controller = new VoiceOutputController({
      windowObj: {
        speechSynthesis: synth,
        SpeechSynthesisUtterance: MockSpeechSynthesisUtterance,
      },
    });
    controller.enableSpeech();

    const userBubbleHtml = renderToStaticMarkup(
      React.createElement(MessageBubble, {
        message: userMessage,
        ttsSupported: true,
        ttsEnabled: true,
        ttsLanguageAvailable: true,
      })
    );
    assert.ok(!userBubbleHtml.includes('btn-msg-tts'));
    assert.ok(!userBubbleHtml.includes('Listen'));

    const streamingBubbleHtml = renderToStaticMarkup(
      React.createElement(MessageBubble, {
        message: assistantMessage,
        isStreaming: true,
        ttsSupported: true,
        ttsEnabled: true,
        ttsLanguageAvailable: true,
      })
    );
    assert.ok(streamingBubbleHtml.includes('disabled="" class="btn-msg-tts'));

    controller.speak(assistantMessage.content, assistantMessage.id);
    assert.equal(synth.spokenUtterances.length, 1);
    assert.equal(controller.getState().speakingMessageId, assistantMessage.id);
    assert.ok(synth.spokenUtterances[0].text.includes('FastAPI is a modern Python web framework.'));

    const activeBridge = createVoiceOutputBridge(controller);
    const chatHtml = renderToStaticMarkup(
      React.createElement(ChatArea, {
        activeConversation: conversation,
        isLoading: false,
        onSendMessage: () => {},
        onSelectSuggestion: () => {},
        voiceOutput: activeBridge,
      })
    );
    assert.ok(chatHtml.includes('Stop (Playing)'));
    assert.ok(chatHtml.includes('btn-msg-tts speaking'));
    assert.ok(chatHtml.includes('▶ Listen'));
    assert.ok(chatHtml.includes('composer-textarea'));

    const cancelsBeforeStop = synth.cancelCalls;
    controller.stop();
    assert.equal(synth.cancelCalls, cancelsBeforeStop + 1);
    assert.equal(controller.getState().speakingMessageId, null);
    assert.equal(controller.getState().isSpeaking, false);
  });

  test('12. Disabling TTS, switching/deleting conversation, overlapping Listen, and unmount cleanup all stop playback', () => {
    const synth = new MockSpeechSynthesis([EN_VOICE]);
    const controller = new VoiceOutputController({
      windowObj: {
        speechSynthesis: synth,
        SpeechSynthesisUtterance: MockSpeechSynthesisUtterance,
      },
    });
    controller.enableSpeech();

    // Overlap: starting second message cancels first
    controller.speak(assistantMessage.content, assistantMessage.id);
    assert.equal(controller.getState().speakingMessageId, assistantMessage.id);
    const cancelsBeforeOverlap = synth.cancelCalls;
    controller.speak(assistantMessage2.content, assistantMessage2.id);
    assert.equal(synth.cancelCalls, cancelsBeforeOverlap + 1);
    assert.equal(controller.getState().speakingMessageId, assistantMessage2.id);

    // Disabling TTS stops playback
    const cancelsBeforeDisable = synth.cancelCalls;
    controller.disableSpeech();
    assert.equal(synth.cancelCalls, cancelsBeforeDisable + 1);
    assert.equal(controller.getState().isSpeaking, false);
    assert.equal(controller.getState().speakingMessageId, null);

    // Switching or deleting conversation calls stop()
    controller.enableSpeech();
    controller.speak(assistantMessage.content, assistantMessage.id);
    const cancelsBeforeStop = synth.cancelCalls;
    controller.stop();
    assert.equal(synth.cancelCalls, cancelsBeforeStop + 1);
    assert.equal(controller.getState().speakingMessageId, null);

    // Unmount cleanup stops active playback and removes listener
    controller.speak(assistantMessage2.content, assistantMessage2.id);
    const cancelsBeforeDispose = synth.cancelCalls;
    controller.dispose();
    assert.equal(synth.cancelCalls, cancelsBeforeDispose + 1);
    assert.equal(synth.listenerCount(), 0);
  });

  test('13. Missing Bangla voice is clearly reported without English fallback and disables Listen', () => {
    const synth = new MockSpeechSynthesis([EN_VOICE]);
    const controller = new VoiceOutputController({
      windowObj: {
        speechSynthesis: synth,
        SpeechSynthesisUtterance: MockSpeechSynthesisUtterance,
      },
    });
    controller.enableSpeech();
    controller.setLanguage('bn-BD');

    const state = controller.getState();
    assert.equal(state.isLanguageAvailable, false);
    assert.equal(state.selectedVoice, null);

    const bridge = createVoiceOutputBridge(controller);
    const bubbleHtml = renderToStaticMarkup(
      React.createElement(MessageBubble, {
        message: assistantMessage,
        ttsSupported: bridge.isSupported,
        ttsEnabled: bridge.isEnabled,
        ttsLanguageAvailable: bridge.isLanguageAvailable,
      })
    );
    assert.ok(bubbleHtml.includes('disabled="" class="btn-msg-tts'));

    controller.speak('বাংলা টেক্সট', assistantMessage.id);
    assert.equal(synth.spokenUtterances.length, 0);
    assert.ok(controller.getState().error?.includes('Bangla'));
  });
});
