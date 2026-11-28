(function(){
  var m=document.querySelector('meta[name="ph-key"]');
  if(!m||!m.content)return;
  var key=m.content,host=document.querySelector('meta[name="ph-host"]').content;
  !function(t,e){var o,n,p,r;e.__SV||(window.posthog=e,e._i=[],e.init=function(i,s,a){function g(t,e){var o=e.split(".");2==o.length&&(t=t[o[0]],e=o[1]);t[e]=function(){t.push([e].concat(Array.prototype.slice.call(arguments,0)))}}(p=t.createElement("script")).type="text/javascript",p.crossOrigin="anonymous",p.async=!0,p.src=s.api_host.replace(".i.posthog.com","-assets.i.posthog.com")+"/static/array.js",(r=t.getElementsByTagName("script")[0]).parentNode.insertBefore(p,r);var u=e;for(void 0!==a?u=e[a]=[]:a="posthog",u.people=u.people||[],u.toString=function(t){var e="posthog";return"posthog"!==a&&(e+="."+a),t||(e+=" (stub)"),e},u.people.toString=function(){return u.toString(1)+" (stub)"},o="capture identify alias people.set people.set_once set_config register register_once unregister opt_out_capturing has_opted_out_capturing opt_in_capturing reset isFeatureEnabled onFeatureFlags getFeatureFlag getFeatureFlagPayload reloadFeatureFlags group updateEarlyAccessFeatureEnrollment getEarlyAccessFeatures getActiveMatchingSurveys getSurveys onSessionId setPersonPropertiesForFlags".split(" "),n=0;n<o.length;n++)g(u,o[n]);e._i.push([i,s,a])},e.__SV=1)}(document,window.posthog||[]);
  // Signed-in pages show compliance records and personal data: no session recording, no autocapture of clicks or
  // text, no surveys, and page addresses without their query string. A person is an opaque id plus role only.
  function dropQuery(u){try{var x=new URL(u);return x.origin+x.pathname;}catch(e){return u;}}
  posthog.init(key,{api_host:host,person_profiles:'identified_only',autocapture:false,capture_pageview:true,
    capture_pageleave:true,disable_session_recording:true,disable_surveys:true,capture_dead_clicks:false,
    capture_exceptions:false,
    before_send:function(ev){
      if(ev&&ev.properties){
        ['$current_url','$referrer','$initial_current_url'].forEach(function(k){
          if(ev.properties[k])ev.properties[k]=dropQuery(ev.properties[k]);
        });
      }
      return ev;
    }});
  var um=document.querySelector('meta[name="ph-uid"]');
  if(um&&um.content)posthog.identify(String(um.content),{role:um.dataset.role});
})();
