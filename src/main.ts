import {
  rootServer,
  RootBotStartState,
  ChannelMessageEvent,
  ChannelMessageCreatedEvent,
  ChannelMessageCreateRequest,
} from "@rootsdk/server-bot";

async function onStarting(state: RootBotStartState) {
  console.log("Bot starting...");

  rootServer.community.channelMessages.on(
    ChannelMessageEvent.ChannelMessageCreated,
    async (evt: ChannelMessageCreatedEvent) => {
      const request: ChannelMessageCreateRequest = {
        channelId: evt.channelId,
        content: "hi",
      };
      await rootServer.community.channelMessages.create(request);
    }
  );
}

(async () => {
  await rootServer.lifecycle.start(onStarting);
})();
