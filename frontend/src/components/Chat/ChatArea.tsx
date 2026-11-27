import React, { useRef, useEffect } from 'react';
import type { ConversationDetail } from '../../types/chat';
import type { UseVoiceOutputReturn } from '../../types/voice';
import { MessageBubble } from './MessageBubble';
import { ThinkingIndicator } from './ThinkingIndicator';
import { MessageComposer } from './MessageComposer';
import { WelcomeScreen } from './WelcomeScreen';

interface ChatAreaProps {
  activeConversation: ConversationDetail | null;
  isLoading: boolean;
  onSendMessage: (message: string) => void;
  onSelectSuggestion: (prompt: string) => void;
  prefillMessage: string;
  voiceOutput?: UseVoiceOutputReturn;
}

export const ChatArea: React.FC<ChatAreaProps> = ({
  activeConversation,
  isLoading,
  onSendMessage,
  onSelectSuggestion,
  prefillMessage,
  voiceOutput,
}) => {
  const messagesEndRef = useRef<HTMLDivElement>(null);

  const messages = activeConversation?.messages || [];
  const hasMessages = messages.length > 0;

  // Auto-scroll to the bottom of the chat on new messages or loading state
  const scrollToBottom = () => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  };

  useEffect(() => {
    scrollToBottom();
  }, [messages, isLoading]);

  return (
    <main className="chat-area" role="main">
      <div className="chat-messages-scrollable">
        {!hasMessages && !isLoading ? (
          <WelcomeScreen onSelectPrompt={onSelectSuggestion} />
        ) : (
          <div className="messages-container">
            {messages.map((msg, index) => {
              const isLast = index === messages.length - 1;
              const isStreaming = isLoading && isLast && msg.role === 'assistant';
              const isWaitingForFirstChunk =
                isLoading && msg.role === 'assistant' && !msg.content && isLast;

              if (isWaitingForFirstChunk) {
                return <ThinkingIndicator key={msg.id} />;
              }

              const isSpeakingThis =
                Boolean(voiceOutput?.isSpeaking) &&
                voiceOutput?.speakingMessageId === msg.id;

              return (
                <MessageBubble
                  key={msg.id}
                  message={msg}
                  isStreaming={isStreaming}
                  ttsSupported={voiceOutput?.isSupported}
                  ttsEnabled={voiceOutput?.isEnabled}
                  ttsLanguageAvailable={voiceOutput?.isLanguageAvailable}
                  isSpeakingThis={isSpeakingThis}
                  onListen={
                    voiceOutput
                      ? (text, messageId) => voiceOutput.speak(text, messageId)
                      : undefined
                  }
                  onStopSpeaking={voiceOutput?.stop}
                />
              );
            })}
            {isLoading && messages.length === 0 && <ThinkingIndicator />}
            <div ref={messagesEndRef} className="scroll-anchor" />
          </div>
        )}
      </div>

      <MessageComposer
        onSend={onSendMessage}
        isLoading={isLoading}
        prefillValue={prefillMessage}
      />
    </main>
  );
};
