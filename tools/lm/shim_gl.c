/*
 * Minimal headless EGL/GLESv2/GLESv3 stub library for headless-phone LiteRT-LM.
 *
 * Google's upstream liblitert-lm.so links libEGL.so, libGLESv2.so, and
 * libGLESv3.so for optional Android OpenGL ES GPU acceleration. When running
 * headless on Google Tensor NPU (--backend npu) or CPU (--backend cpu) without
 * Android SurfaceFlinger/gralloc, these safe no-op stubs satisfy Bionic's
 * dynamic linker cleanly without pulling in Android display libraries.
 *
 * License: AGPL-3.0-only
 */

#include <stddef.h>
#include <stdint.h>

/* EGL stubs */
unsigned int eglBindAPI(unsigned int api) { (void)api; return 0; }
unsigned int eglChooseConfig(void *dpy, const int *attr, void **cfgs, int sz, int *num) {
    (void)dpy; (void)attr; (void)cfgs; (void)sz;
    if (num) *num = 0;
    return 0;
}
void *eglCreateContext(void *dpy, void *cfg, void *share, const int *attr) {
    (void)dpy; (void)cfg; (void)share; (void)attr;
    return NULL;
}
void *eglCreatePbufferSurface(void *dpy, void *cfg, const int *attr) {
    (void)dpy; (void)cfg; (void)attr;
    return NULL;
}
unsigned int eglDestroyContext(void *dpy, void *ctx) { (void)dpy; (void)ctx; return 0; }
unsigned int eglDestroySurface(void *dpy, void *surf) { (void)dpy; (void)surf; return 0; }
void *eglGetCurrentContext(void) { return NULL; }
void *eglGetCurrentDisplay(void) { return NULL; }
void *eglGetDisplay(void *native_dpy) { (void)native_dpy; return NULL; }
int eglGetError(void) { return 0x3001; /* EGL_NOT_INITIALIZED */ }
void *eglGetProcAddress(const char *procname) { (void)procname; return NULL; }
unsigned int eglInitialize(void *dpy, int *major, int *minor) {
    (void)dpy; (void)major; (void)minor;
    return 0;
}
unsigned int eglMakeCurrent(void *dpy, void *draw, void *read, void *ctx) {
    (void)dpy; (void)draw; (void)read; (void)ctx;
    return 0;
}
const char *eglQueryString(void *dpy, int name) { (void)dpy; (void)name; return NULL; }

/* GLESv2 / GLESv3 stubs */
void glActiveTexture(unsigned int tex) { (void)tex; }
void glAttachShader(unsigned int prog, unsigned int shader) { (void)prog; (void)shader; }
void glBindBuffer(unsigned int target, unsigned int buf) { (void)target; (void)buf; }
void glBindFramebuffer(unsigned int target, unsigned int fb) { (void)target; (void)fb; }
void glBindTexture(unsigned int target, unsigned int tex) { (void)target; (void)tex; }
void glBufferData(unsigned int target, ptrdiff_t size, const void *data, unsigned int usage) {
    (void)target; (void)size; (void)data; (void)usage;
}
void glBufferSubData(unsigned int target, ptrdiff_t off, ptrdiff_t size, const void *data) {
    (void)target; (void)off; (void)size; (void)data;
}
void glClear(unsigned int mask) { (void)mask; }
void glCompileShader(unsigned int shader) { (void)shader; }
unsigned int glCreateProgram(void) { return 0; }
unsigned int glCreateShader(unsigned int type) { (void)type; return 0; }
void glDeleteBuffers(int n, const unsigned int *bufs) { (void)n; (void)bufs; }
void glDeleteFramebuffers(int n, const unsigned int *fbs) { (void)n; (void)fbs; }
void glDeleteProgram(unsigned int prog) { (void)prog; }
void glDeleteShader(unsigned int shader) { (void)shader; }
void glDeleteTextures(int n, const unsigned int *texs) { (void)n; (void)texs; }
void glFinish(void) {}
void glFlush(void) {}
void glFramebufferTexture2D(unsigned int target, unsigned int att, unsigned int textarget,
                            unsigned int tex, int level) {
    (void)target; (void)att; (void)textarget; (void)tex; (void)level;
}
void glGenBuffers(int n, unsigned int *bufs) {
    if (bufs) { for (int i = 0; i < n; i++) bufs[i] = 0; }
}
void glGenFramebuffers(int n, unsigned int *fbs) {
    if (fbs) { for (int i = 0; i < n; i++) fbs[i] = 0; }
}
void glGenTextures(int n, unsigned int *texs) {
    if (texs) { for (int i = 0; i < n; i++) texs[i] = 0; }
}
unsigned int glGetError(void) { return 0x0502; /* GL_INVALID_OPERATION */ }
void glGetIntegerv(unsigned int pname, int *data) { (void)pname; if (data) *data = 0; }
void glGetProgramInfoLog(unsigned int prog, int bufsize, int *len, char *log) {
    (void)prog; (void)bufsize;
    if (len) *len = 0;
    if (log && bufsize > 0) log[0] = '\0';
}
void glGetProgramiv(unsigned int prog, unsigned int pname, int *params) {
    (void)prog; (void)pname;
    if (params) *params = 0;
}
void glGetShaderInfoLog(unsigned int shader, int bufsize, int *len, char *log) {
    (void)shader; (void)bufsize;
    if (len) *len = 0;
    if (log && bufsize > 0) log[0] = '\0';
}
void glGetShaderiv(unsigned int shader, unsigned int pname, int *params) {
    (void)shader; (void)pname;
    if (params) *params = 0;
}
const unsigned char *glGetString(unsigned int name) { (void)name; return NULL; }
int glGetUniformLocation(unsigned int prog, const char *name) { (void)prog; (void)name; return -1; }
void glLinkProgram(unsigned int prog) { (void)prog; }
void *glMapBufferRange(unsigned int target, ptrdiff_t off, ptrdiff_t len, unsigned int access) {
    (void)target; (void)off; (void)len; (void)access;
    return NULL;
}
void glShaderSource(unsigned int shader, int count, const char *const *str, const int *len) {
    (void)shader; (void)count; (void)str; (void)len;
}
void glTexParameteri(unsigned int target, unsigned int pname, int param) {
    (void)target; (void)pname; (void)param;
}
void glTexSubImage2D(unsigned int target, int level, int xoff, int yoff, int w, int h,
                     unsigned int fmt, unsigned int type, const void *pixels) {
    (void)target; (void)level; (void)xoff; (void)yoff; (void)w; (void)h;
    (void)fmt; (void)type; (void)pixels;
}
void glUniform1i(int loc, int v0) { (void)loc; (void)v0; }
void glUniform4fv(int loc, int count, const float *val) { (void)loc; (void)count; (void)val; }
void glUniform4iv(int loc, int count, const int *val) { (void)loc; (void)count; (void)val; }
unsigned char glUnmapBuffer(unsigned int target) { (void)target; return 0; }
void glUseProgram(unsigned int prog) { (void)prog; }
void glViewport(int x, int y, int w, int h) { (void)x; (void)y; (void)w; (void)h; }
