import "../globals.css";

export const dynamic = "force-dynamic";

export default function SignIn() {
  return (
    <main id="main" className="cm-main cm-signin">
      <h1>Sign in</h1>
      <form className="cm-form cm-card" method="post" action="/session">
        <label>Access token
          <input name="token" type="password" autoComplete="off" required />
        </label>
        <p className="cm-hint">Your administrator issues the token. Single sign-on replaces this step when it is connected.</p>
        <div className="cm-form-actions"><button type="submit" className="cm-btn cm-btn-primary">Sign in</button></div>
      </form>
    </main>
  );
}
